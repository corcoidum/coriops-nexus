"""합성 제출 전 별도 지정한 요청 대장과 네 종류의 DB 행을 개별 대조한다."""

from collections import Counter
from copy import deepcopy
from hashlib import sha256
import json

from scripts.backup_lab_check import at, same_evidence


# 요청 끝자리, 원접수, 원버전, 순번, 행동, 사유, 근거, 계정. DB와 seed 결과를 읽어 만들지 않는다.
PLAN = (
    (1, "3001", 1, 1, "CANCEL", "DUPLICATE", "REGISTER", "lab-review"),
    (2, "3001", 2, 2, "TAKEOVER", "DUPLICATE", "STOP", "lab-report"),
    (3, "3001", 3, 3, "RECHECK", "DUPLICATE", "ORDER", "lab-report"),
    (4, "3106", 7, 1, "CORRECT", "HOLD", "REPORT", "lab-review"),
    (5, "3107", 4, 1, "CORRECT", "HOLD", "REPORT", "lab-review"),
    (6, "3108", 5, 1, "CORRECT", "HOLD", "REPORT", "lab-review"),
    (7, "3109", 4, 1, "CORRECT", "HOLD", "REPORT", "lab-review"),
)


def expected_rows():
    rows = []
    for n, suffix, version, step, action, reason, evidence, actor in PLAN:
        key = f"00000000-0000-4000-8000-00000000000{n}"
        case = "00000000-0000-0000-0000-00000000" + suffix
        chart = "T-" + suffix
        hold, reviews = {"3001": (None, 0), "3106": (5, 4), "3107": (4, 1),
                         "3108": (5, 2), "3109": (4, 1)}[suffix]
        held = hold is not None
        basis = dict(flags=["HOLD"] if held else [], order="MATCH" if held else "ABSENT",
                     received=held, checked=False, hold=hold, review_count=reviews)
        body = dict(request_id=[key], version=[str(version)], action=[action], reason=[reason],
                    evidence=[evidence], confirmed=["1"])
        fingerprint = sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        rows.extend([
            ("ISSUED", key, actor, "STOP_lab", [case, version, step - 1, basis], "", None),
            ("DONE", key, actor, "STOP_lab", [], fingerprint, case),
            ("EVENT", key, actor, case, version, step, action, reason, evidence, basis, at(5), chart),
            ("AUDIT", key, actor, "CREATE", "correction_" + action.lower(), chart, "OK:" + key, at(5)),
        ])
    return rows


def read_rows(db):
    # 각 표를 따로 읽어 JOIN에서 빠지는 고아·중복·추가 행도 검출한다.
    rows = db.exec_driver_sql("""
        SELECT f.phase, f.request_id::text, s.username, f.operation, f.targets, f.fingerprint, f.result_id::text
        FROM form_events f LEFT JOIN staff s ON s.id=f.actor_id
        WHERE left(f.operation,5)='STOP_' OR f.request_id IN (SELECT id FROM correction_events)
    """).all()
    rows += db.exec_driver_sql("""
        SELECT 'EVENT', e.id::text, s.username, e.lab_id::text, e.source_version, e.step,
               e.action, e.reason, e.evidence, e.basis, e.created_at, p.chart_no
        FROM correction_events e LEFT JOIN staff s ON s.id=e.actor_id AND s.username=e.actor_label
        LEFT JOIN lab_cases l ON l.id=e.lab_id LEFT JOIN patients p ON p.id=l.patient_id
    """).all()
    rows += db.exec_driver_sql("""
        SELECT 'AUDIT', a.id::text, s.username, a.action, a.target_type, a.subject_ref, a.outcome, a.at
        FROM access_logs a LEFT JOIN staff s ON s.id=a.actor_id AND s.username=a.actor_label
        WHERE (a.action='CREATE' AND left(a.target_type,11)='correction_')
              OR a.id IN (SELECT id FROM correction_events) OR (left(a.outcome,3)='OK:' AND a.target_type<>'lab_hold')
    """).all()
    return list(map(tuple, rows))


def verify_rows(rows):
    expected = expected_rows()
    keys = Counter((row[0], row[1]) for row in rows)
    if keys != Counter(row[:2] for row in expected):
        raise ValueError("CORRECTION_KEY_MISMATCH")
    actual = {row[:2]: row for row in rows}
    if any(not same_evidence(actual[row[:2]], row) for row in expected):
        raise ValueError("CORRECTION_DATA_MISMATCH")
    return len({key for phase, key in keys if phase == "EVENT"})


def negative_controls(rows):
    # 읽기 전용 연결에서 수집한 사본에만 오류를 주입한다. 보호 트리거와 원본 DB는 유지한다.
    verify_rows(rows)
    source = sorted(deepcopy(rows), key=lambda r: (r[1], r[0]))
    faults = [source[:-1], [*source, source[-1]], [*source, ("EVENT", "extra")]]
    for phase, column, index in (("DONE", 5, None), ("ISSUED", 4, 1), ("ISSUED", 4, 2),
                                 ("AUDIT", 1, None), ("EVENT", 3, None), ("DONE", 6, None)):
        changed = [list(row) for row in deepcopy(source)]
        group = [row for row in changed if row[0] == phase]
        left, right = (group[0], group[-1]) if phase in ("AUDIT", "EVENT") or column == 6 else (group[1], group[2])
        if index is None:
            left[column], right[column] = right[column], left[column]
        else:
            left[column][index], right[column][index] = right[column][index], left[column][index]
        faults.append(list(map(tuple, changed)))
    changed = deepcopy(source)
    next(r for r in changed if r[0] == "ISSUED")[4][1] = True  # JSON true와 발급 버전 1 구별
    faults.append(changed)
    for fault in faults:
        try:
            verify_rows(fault)
        except ValueError:
            continue
        raise RuntimeError("CORRECTION_FAULT_MISSED")
    return len(faults)
