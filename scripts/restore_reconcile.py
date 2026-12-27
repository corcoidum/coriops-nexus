"""합성 복원 리허설 전용. 봉인된 사본 E를 복원 밖의 근거와 양방향으로 대조한다. 재개를 허가하지 않는다.

한 읽기 전용 스냅샷만 읽는다. 표준입력의 근거는 출처를 섞지 않고 각각 비교한다.
  ORDER 원의뢰, INTAKE 원접수, STOP_LEDGER 수기 중지대장, STATE_BASELINE 상태 기준표, AUDIT_ANCHOR 외부 감사 순번, COPY 사본 SQL
UUID가 없으면 후보만 보이고 잇지 않는다. 출력은 분류·출처·UUID·건수뿐이며 최종 결과는 항상 HOLD_EXCEL이다.
"""

from collections import Counter
from datetime import date, datetime
import hashlib
import json
import re
import sys
from uuid import UUID

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection

from app.kernel.access_log import AccessLogger
from app.kernel.database import transaction
from scripts.audit_checkpoint import parse
from scripts.backup_lab_check import HOLD_AUDIT_SQL
from scripts.restore_seal import RestoreStop, require_sealed


HELD = 3  # 정상 종료도 0이 아니다. 뒤에 이어 붙인 명령이 재개로 이어지지 않게 한다.
UNKNOWN = "NOT_RECORDED_IN_VERSION"
KINDS = ("LAB", "BIOPSY", "CLO", "STOOL")
FIELDS = ("kind", "chart_no", "date", "report_ref", "exam_kinds")
# 비교하지 못하는 자료. 할 일은 행 전체의 요약값이 달라진 사실까지만 알린다.
# 결과값, 기준표가 스스로 담은 원의뢰·체인 판정, 기준표에 없는 사본의 세션도 보지 않는다.
NOT_COMPARED = ("tasks", "ledger_exports", "ledger_handoffs", "retention", "result_values", "baseline_orders",
                "baseline_chain", "unlisted_sessions", "patient_names")


# ---------- 사본 읽기

def review_state(received: bool, items: list, history: list | None, reviewed: bool, reported: bool) -> tuple:
    """(위급 미보고, 검토 상태). 앱의 단계 함수를 쓰지 않는다. 보류·정정과 섞지 않고 원행과 이력만 본다."""
    critical = [item["name"] for item in items if item.get("critical") is True]
    history = history or []
    started = bool(history) and history[-1]["action"] == "REVIEW_STARTED"
    settled = next((event for event in reversed(history) if event["action"] != "REVIEW_STARTED"), None)
    if not critical:
        unreported = False
    elif settled is None:  # 이력이 생기기 전의 회차
        unreported = not reported
    else:
        unreported = (settled["action"], settled["items"]) != ("REPORT", critical) or not (started or reported)
    review = "NO_RESULT" if not received else "STARTED" if started else "CONFIRMED" if reviewed else "UNCONFIRMED"
    return unreported, review


def read_copy(db: Connection) -> dict:
    """표가 없는 버전의 보류·정정은 0건이 아니라 UNKNOWN이다.

    transaction() 안에서 부른다. 체인 검증도 그 연결을 함께 써야 행과 감사가 같은 시점이 된다."""
    def rows(sql):
        return db.execute(text(sql)).mappings().all()

    tables = set(db.scalars(text("SELECT tablename FROM pg_tables WHERE schemaname='public'")))
    holds, corrections, orders = UNKNOWN, UNKNOWN, None
    if "lab_holds" in tables:
        holds = {row["case_id"]: [row["reason"], row["case_version"]] for row in rows(
            "SELECT case_id::text, reason, case_version FROM lab_holds")}
    if "correction_events" in tables:
        corrections = {row["id"]: [row["step"], row["action"]] for row in rows("""
            SELECT DISTINCT ON (coalesce(lab_id, exam_id)) coalesce(lab_id, exam_id)::text AS id, step, action
            FROM correction_events ORDER BY coalesce(lab_id, exam_id), step DESC""")}
    if "lab_orders" in tables:
        orders = {row["id"]: dict(row, kind="LAB") for row in rows("""
            SELECT id::text, chart_no, received_date::text AS date, report_ref, exam_kinds FROM lab_orders""")}

    receipts = {}
    for row in rows("""
            SELECT l.id::text, p.chart_no, l.received_date::text AS date, l.report_ref, l.exam_kinds, l.version,
                   l.checked_at IS NOT NULL AS closed, l.items, l.result_received,
                   to_jsonb(l)->'review_history' AS history, to_jsonb(l)->>'reviewed_at' IS NOT NULL AS reviewed,
                   l.critical_reported_at IS NOT NULL AS reported
            FROM lab_cases l JOIN patients p ON p.id = l.patient_id"""):
        unreported, review = review_state(row["result_received"], row["items"], row["history"], row["reviewed"],
                                          row["reported"])
        receipts[row["id"]] = dict(
            kind="LAB", **{name: row[name] for name in ("chart_no", "date", "report_ref", "exam_kinds", "version", "closed")},
            hold=holds if holds == UNKNOWN else holds.get(row["id"]), unreported=unreported,
            review=UNKNOWN if row["history"] is None else review,
            correction=corrections if corrections == UNKNOWN else corrections.get(row["id"]))
    for row in rows("""
            SELECT e.id::text, e.kind, p.chart_no, e.exam_date::text AS date, coalesce(e.report_ref, '') AS report_ref,
                   e.version, EXISTS (SELECT FROM exam_results r WHERE r.exam_id = e.id) AS closed
            FROM exams e JOIN patients p ON p.id = e.patient_id"""):
        # 보류·위급은 혈액 회차에만 있다. closed는 결과 행의 유무다.
        receipts[row["id"]] = dict(row, exam_kinds=[], hold=None, unreported=False, review="NOT_LAB",
                                   correction=corrections if corrections == UNKNOWN else corrections.get(row["id"]))
        del receipts[row["id"]]["id"]

    accounts = {row["id"]: dict(row) for row in rows("""
        SELECT s.id::text, s.active, s.must_change_password AS reset,
               ARRAY(SELECT role FROM staff_roles r WHERE r.staff_id = s.id ORDER BY role) AS roles,
               (SELECT count(*) FROM permission_history h WHERE h.staff_id = s.id) AS changes
        FROM staff s""")}
    sessions = {row["id"]: [row["staff_id"], row["revoked"]] for row in rows(
        "SELECT id::text, staff_id::text, revoked_at IS NOT NULL AS revoked FROM auth_sessions")}
    audited = {row["target_type"]: row["n"] for row in rows("""
        SELECT target_type, count(*) AS n FROM access_logs WHERE (target_type, action) IN
            (('lab_entry','CREATE'), ('lab_check','UPDATE'), ('lab_hold','CREATE'))
            AND (outcome = 'OK' OR outcome LIKE 'OK:%') GROUP BY target_type""")}
    links = []
    if holds != UNKNOWN:
        # 공용 SQL은 보류 행의 UUID를 준다. 회차별 판정에 붙도록 회차 UUID로 바꾼다. 보류 행이 없는 감사는 감사 행 UUID다.
        owner = {row["id"]: row["case_id"] for row in rows("SELECT id::text, case_id::text FROM lab_holds")}
        links = [[link, owner.get(str(key), str(key))] for link, key in db.exec_driver_sql(HOLD_AUDIT_SQL)]
    tasks = "\n".join(json.dumps(row, sort_keys=True) for row in db.scalars(text(
        "SELECT to_jsonb(t) FROM tasks t ORDER BY id")))
    chain = AccessLogger(db.engine).verify()
    return dict(schema=db.scalar(text("SELECT version_num FROM alembic_version")), tail=chain["last"] and chain["last"].hash,
                receipts=receipts, orders=orders, accounts=accounts, sessions=sessions, audited=audited, links=links,
                tasks=hashlib.sha256(tasks.encode()).hexdigest(), sequence=chain["count"], chain_ok=chain["ok"])


def anchored(db: Connection, baseline: dict) -> bool:
    return db.scalar(text("SELECT hash FROM access_logs WHERE sequence_no=:n"), {"n": baseline["count"]}) in (
        None, baseline["last_hash"])


# ---------- 근거 확인

def _text(value, *, empty=False) -> bool:
    return isinstance(value, str) and value.isprintable() and (empty or value != "")


def _row(row: dict, *, seq=False) -> dict:
    """원접수에는 이름을 붙일 수 있다. 작업본의 보충 대상을 확인하는 데만 쓰고 비교 결과에는 내지 않는다."""
    known = {"id", *FIELDS} | ({"seq", "at"} if seq else set())
    if seq and "patient_name" in row:
        known.add("patient_name")
        if not _text(row["patient_name"]) or not re.match("테스트|합성", row["patient_name"]):
            raise RestoreStop("INVALID_EVIDENCE")
    if (set(row) != known or row["kind"] not in KINDS or not _text(row["report_ref"], empty=True)
            or not re.fullmatch("T-[A-Za-z0-9-]+", row["chart_no"]) or not isinstance(row["exam_kinds"], list)
            or not all(map(_text, row["exam_kinds"])) or date.fromisoformat(row["date"]).isoformat() != row["date"]):
        raise RestoreStop("INVALID_EVIDENCE")
    return dict(row, id=None if row["id"] is None else str(UUID(row["id"])), exam_kinds=sorted(row["exam_kinds"]))


def validate(evidence: dict) -> None:
    """DB를 읽거나 쓰기 전에 형식을 끝까지 본다. 제약 오류의 DETAIL로 근거의 값이 DB 로그에 남지 않게 한다."""
    if (not isinstance(evidence, dict) or not set(evidence) <= {"orders", "intakes", "stops", "state", "audit", "window"}
            or type(evidence["window"]["final_sequence"]) is not int):
        raise RestoreStop("INVALID_EVIDENCE")
    for name in ("orders", "intakes", "stops"):
        rows = evidence.get(name)
        if rows is None:
            continue
        for row in rows:
            if name == "stops":
                if set(row) != {"id", "reason", "seq", "at"} or not _text(row["reason"]):
                    raise RestoreStop("INVALID_EVIDENCE")
                UUID(row["id"])
            else:
                _row(row, seq=name == "intakes")
            if name != "orders":
                _time(row["at"])
                if type(row["seq"]) is not int:
                    raise RestoreStop("INVALID_EVIDENCE")
    _baseline(evidence.get("state"))


def _baseline(state: dict | None) -> None:
    """기준표의 키는 판정에 그대로 출력된다. 앱이 쓰는 표준 UUID 표기가 아니면 고치지 않고 멈춘다."""
    for name in ("receipts", "accounts", "sessions") if state is not None else ():
        for key in state[name]:
            if str(UUID(key)) != key:
                raise RestoreStop("INVALID_EVIDENCE")


def _time(value: str) -> datetime:
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        raise RestoreStop("INVALID_EVIDENCE")
    return moment


def coverage(evidence: dict) -> list[str]:
    """구간을 덮지 못한 이유. 자료가 스스로 '전체'라고 적은 것은 근거로 쓰지 않는다. 시각은 시간대를 맞춰 비교한다."""
    window = {name: _time(evidence["window"][name]) for name in ("restored_at", "confirmed_at", "outage_at", "cutover_at")}
    start, end = min(window["restored_at"], window["confirmed_at"]), window["cutover_at"]
    found = []
    # 장애가 복원점이나 마지막 확인점보다 앞이면 옛 기준표가 장애 시점의 것으로 통과한다. 같은 시각은 받는다.
    if not max(window["restored_at"], window["confirmed_at"]) <= window["outage_at"] <= end:
        found.append("WINDOW_INVALID")
    if evidence.get("orders") is None:
        found.append("ORDERS_MISSING")
    if evidence.get("intakes") is None or evidence.get("stops") is None:
        found.append("REGISTER_MISSING")
    else:
        entries = sorted([*evidence["intakes"], *evidence["stops"]], key=lambda row: row["seq"])
        times = [_time(row["at"]) for row in entries]
        # 원접수와 중지대장은 한 순번을 함께 쓴다. 한 줄이 빠지면 어느 쪽이 빠졌는지 몰라도 멈춘다.
        if [row["seq"] for row in entries] != list(range(1, evidence["window"]["final_sequence"] + 1)):
            found.append("REGISTER_SEQUENCE_GAP")
        if (_time(evidence["window"]["register_opened_at"]) > start or times != sorted(times)
                or any(moment > end for moment in times)):
            found.append("REGISTER_PERIOD_GAP")
    state, anchor = evidence.get("state"), evidence.get("audit")
    for name, source in (("STATE_BASELINE", state), ("AUDIT_BASELINE", anchor)):
        if source is None:
            found.append(name + "_MISSING")
        elif not window["outage_at"] <= _time(source["at"]) <= end:
            found.append(name + "_NOT_AT_OUTAGE")
    if state is not None and anchor is not None and state["sequence"] != anchor["count"]:
        found.append("BASELINE_SEQUENCE_MISMATCH")
    return found


# ---------- 대조

class Findings:
    def __init__(self):
        self.rows = {}

    def add(self, code, key, *sources, **detail):
        row = self.rows.setdefault((code, key), dict(code=code, id=key, sources=[]))
        row["sources"] = sorted({*row["sources"], *sources})
        row.update(detail)

    def codes(self, key):
        return sorted(code for code, found in self.rows if found == key)


def omitted(source: dict) -> dict:
    """업무 행 수와 성공 감사 행 수의 차이. 어느 회차의 감사인지는 추정하지 않는다."""
    labs = [row for row in source["receipts"].values() if row["kind"] == "LAB"]
    saved = dict(lab_entry=len(labs), lab_check=sum(row["closed"] for row in labs),
                 lab_hold=sum(row["hold"] not in (None, UNKNOWN) for row in labs))
    return {name: count - source["audited"].get(name, 0) for name, count in saved.items()
            if count != source["audited"].get(name, 0)}


def _states(found, key, wanted, actual):
    """상태는 항목마다 따로 본다. 위급이 보류를 가리거나 버전 하나로 뭉뚱그리지 않는다."""
    source = "STATE_BASELINE"
    if wanted["version"] != actual["version"]:
        found.add("VERSION_BEHIND" if actual["version"] < wanted["version"] else "VERSION_AHEAD", key, source)
    if wanted["closed"] != actual["closed"]:
        found.add("CLOSE_MISSING" if wanted["closed"] else "CLOSE_EXTRA", key, source)
    if wanted["unreported"] != actual["unreported"]:
        found.add("CRITICAL_CONFLICT" if wanted["unreported"] else "CRITICAL_BEHIND", key, source)
    # 어느 한쪽 버전이 적을 수 없던 상태는 같다고도 다르다고도 하지 않는다. 기준표에 미결이 있을 때만 회차에 남긴다.
    unknown = {name for name in ("review", "hold", "correction") if UNKNOWN in (wanted[name], actual[name])}
    for name, value in (("review", wanted["review"] == "STARTED"), ("hold", wanted["hold"]), ("correction", wanted["correction"])):
        if name in unknown and value and wanted[name] != UNKNOWN:
            found.add(name.upper() + "_NOT_RECORDED", key, source)
    if "review" not in unknown and wanted["review"] != actual["review"]:
        found.add("REVIEW_MISMATCH", key, source)
    if "hold" not in unknown and wanted["hold"] != actual["hold"]:
        found.add("HOLD_MISSING" if actual["hold"] is None else "HOLD_EXTRA" if wanted["hold"] is None
                  else "HOLD_MISMATCH", key, source)
    if "correction" not in unknown and wanted["correction"] != actual["correction"]:
        before, after = ((row["correction"] or [0]) for row in (actual, wanted))
        found.add("CORRECTION_BEHIND" if before[0] < after[0] else "CORRECTION_AHEAD" if before[0] > after[0]
                  else "CORRECTION_MISMATCH", key, source)


def _documents(found, name, rows, actual):
    """원의뢰·원접수 한 종류를 사본과 양방향으로 잇는다. UUID가 있는 행만 잇고 나머지는 후보로 남긴다."""
    rows = [_row(row, seq=name == "INTAKE") for row in rows]
    ids = Counter(row["id"] for row in rows if row["id"])
    refs = Counter((row["kind"], row["report_ref"]) for row in rows if row["report_ref"])
    seen, candidates = {}, set()
    for number, row in enumerate(rows, 1):
        key = row["id"]
        if ids[key] > 1 or refs[row["kind"], row["report_ref"]] > 1:
            found.add("DUPLICATE_KEY", key or f"{name}#{number}", name)
            candidates.add(key)
        elif key is None:
            same = sorted(other for other, saved in actual.items() if saved["kind"] == row["kind"] and (
                saved["report_ref"] == row["report_ref"] != ""
                or (saved["chart_no"], saved["date"]) == (row["chart_no"], row["date"])))
            found.add("AMBIGUOUS_MATCH" if same else "MISSING_IN_COPY", f"{name}#{number}", name, candidates=same)
            candidates.update(same)
        else:
            seen[key] = row
            if key not in actual:
                found.add("MISSING_IN_COPY", key, name)
            elif actual[key]["chart_no"] != row["chart_no"]:
                found.add("UUID_OTHER_TARGET", key, name)
            elif fields := [field for field in FIELDS if field != "chart_no" and row[field] != (
                    sorted(actual[key][field]) if field == "exam_kinds" else actual[key][field])]:
                found.add("FIELD_MISMATCH", key, name, fields=fields)
    for key in actual.keys() - seen.keys() - candidates:
        found.add("ONLY_IN_COPY", key, name)
    return seen, candidates


def reconcile(evidence: dict, copy: dict, anchor_ok: bool) -> dict:
    validate(evidence)
    gaps, found = coverage(evidence), Findings()
    actual, state = copy["receipts"], evidence.get("state")
    orders = intakes = None
    stopped = {}
    if evidence.get("orders") is not None:
        # 원의뢰 표가 없는 버전은 사본과 비교하지 못한다. 원접수와의 충돌은 그대로 본다.
        orders, _ = _documents(found if copy["orders"] is not None else Findings(), "ORDER", evidence["orders"],
                               copy["orders"] or {})
    if evidence.get("intakes") is not None:
        intakes, unlinked = _documents(found, "INTAKE", evidence["intakes"], actual)
    if orders and intakes:
        for key in orders.keys() & intakes.keys():
            if any(orders[key][field] != intakes[key][field] for field in FIELDS):
                found.add("SOURCE_CONFLICT", key, "ORDER", "INTAKE")

    if state is not None:
        for key, wanted in state["receipts"].items():
            if key not in actual:
                found.add("MISSING_IN_COPY", key, "STATE_BASELINE")
                if wanted["hold"] not in (None, UNKNOWN):
                    found.add("HOLD_MISSING", key, "STATE_BASELINE")
            else:
                _states(found, key, wanted, actual[key])
        for key in actual.keys() - state["receipts"].keys():
            found.add("ONLY_IN_COPY", key, "STATE_BASELINE")
        if intakes is not None:
            outage = _time(evidence["window"]["outage_at"])
            before = {str(UUID(row["id"])) for row in evidence["intakes"] if row["id"] and _time(row["at"]) < outage}
            # 장애 뒤 수기로만 받은 접수는 기준표에 없는 것이 맞다.
            for key in (before ^ state["receipts"].keys()) - unlinked:
                found.add("SOURCE_CONFLICT", key, "INTAKE", "STATE_BASELINE")
        # 기준표 자체의 업무와 감사가 어긋나면 기준으로 쓸 수 없다.
        for target in omitted(state):
            found.add("SOURCE_CONFLICT", target, "STATE_BASELINE")
        if state["tasks"] != copy["tasks"]:
            found.add("UNSUPPORTED_CHANGED", "tasks", "STATE_BASELINE")
        for key in state["accounts"].keys() | copy["accounts"].keys():
            wanted, account = state["accounts"].get(key), copy["accounts"].get(key)
            if wanted is None or account is None:
                found.add("ACCOUNT_MISSING" if account is None else "ACCOUNT_EXTRA", key, "STATE_BASELINE")
                continue
            fields = [name for name in ("active", "roles", "reset", "changes") if wanted[name] != account[name]]
            if any(state["sessions"].get(number, [key, revoked])[1] != revoked
                   for number, (owner, revoked) in copy["sessions"].items() if owner == key):
                fields.append("sessions")
            if fields:
                found.add("ACCOUNT_REVERTED", key, "STATE_BASELINE", fields=sorted(fields))

    if evidence.get("stops") is not None:
        stopped = {str(UUID(row["id"])): row["reason"] for row in evidence["stops"]}
        if len(stopped) != len(evidence["stops"]):
            found.add("DUPLICATE_KEY", None, "STOP_LEDGER")
        for key, reason in stopped.items():
            hold = actual[key]["hold"] if key in actual else None
            if hold is None:
                found.add("HOLD_MISSING", key, "STOP_LEDGER")
            elif hold == UNKNOWN:
                # 이 버전은 보류를 적을 수 없었다. 사라진 것과 구분하고, 회차는 수기 근거로 미결에 남긴다.
                found.add("HOLD_NOT_RECORDED", key, "STOP_LEDGER")
            elif hold[0] != reason:
                found.add("HOLD_MISMATCH", key, "STOP_LEDGER")
        for key, row in actual.items():
            if row["hold"] not in (None, UNKNOWN) and key not in stopped:
                found.add("HOLD_EXTRA", key, "STOP_LEDGER")
        if state is not None:
            held = {key for key, row in state["receipts"].items() if row["hold"] not in (None, UNKNOWN)}
            outage = _time(evidence["window"]["outage_at"])
            # 기준표가 담을 수 없는 보류는 충돌이 아니다: 장애 뒤에 적었거나, 보류를 적지 못하는 버전이다.
            unseen = {str(UUID(row["id"])) for row in evidence["stops"] if _time(row["at"]) >= outage} | {
                key for key, row in state["receipts"].items() if row["hold"] == UNKNOWN}
            for key in (held ^ stopped.keys()) - (unseen - held):
                found.add("SOURCE_CONFLICT", key, "STATE_BASELINE", "STOP_LEDGER")

    for target, count in omitted(copy).items():
        found.add("AUDIT_OMITTED" if count > 0 else "AUDIT_EXTRA", target, "COPY", count=abs(count))
    links = Counter(link for link, _ in copy["links"])
    for link, key in copy["links"]:
        if link in ("MISMATCH", "AUDIT_ONLY"):
            found.add("AUDIT_LINK_MISMATCH", key, "COPY", link=link)
    audit = _audit(found, evidence.get("audit"), copy, anchor_ok)
    if audit.get("lost"):
        # 사라진 감사 행의 내용을 직접 증명하는 근거는 없다. 다른 차이가 있어도 그것으로 설명된 셈 치지 않는다.
        gaps.append("AUDIT_TAIL_UNEXPLAINED")
    if any(code == "SOURCE_CONFLICT" for code, _ in found.rows):
        gaps.append("SOURCE_CONFLICT")
    if copy["orders"] is None or any(UNKNOWN in (row["hold"], row["review"], row["correction"])
                                     for rows in (actual, state["receipts"] if state else {}) for row in rows.values()):
        gaps.append(UNKNOWN)

    if state is not None and evidence.get("stops") is not None and any(
            row["hold"] == UNKNOWN for row in state["receipts"].values()):
        # 기준표가 보류를 적지 못하는 버전이면 중지대장의 누락을 맞춰 볼 다른 자료가 없다. 순번까지 다시 매기면 모른다.
        gaps.append("STOP_LEDGER_UNCORROBORATED")

    receipts = {}
    known = state["receipts"] if state else {}
    for key in sorted(actual.keys() | known.keys() | (intakes or {}).keys() | stopped.keys()):
        # 어느 한쪽이라도 미결이면 미결이다. 사본에 없다고 끝난 것으로 보지 않는다.
        sides = {source: _pending(rows[key]) for source, rows in (("COPY", actual), ("STATE_BASELINE", known)) if key in rows}
        if key in stopped:
            sides["STOP_LEDGER"] = ["HOLD"]
        receipts[key] = dict(pending=sorted({name for names in sides.values() for name in names}), findings=found.codes(key),
                             in_copy=key in actual, hold_sources=sorted(s for s, names in sides.items() if "HOLD" in names))
    gaps = sorted(set(gaps))
    reasons = sorted({code for code, _ in found.rows} | ({"COVERAGE_UNKNOWN"} if gaps else set())
                     | ({"RECEIPTS_PENDING"} if any(row["pending"] for row in receipts.values()) else set()))
    # 작업본의 관문이 같은 결과인지 확인하는 지문이다. copy는 비교에 쓰는 항목의 지문이며 사본 전체의 지문이 아니다.
    source = dict(version=copy["schema"], copy=_digest(copy), evidence=_digest(evidence))
    return dict(decision="HOLD_EXCEL", source=source, reasons=[*reasons, "RESUME_POLICY_UNDECIDED"],
                coverage=dict(complete=not gaps, gaps=gaps), audit=audit, audit_links=dict(sorted(links.items())),
                findings=sorted(found.rows.values(), key=lambda row: (row["code"], str(row["id"]))),
                receipts=receipts, not_compared=list(NOT_COMPARED))


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _pending(row):
    return [name for name, on in (
        ("HOLD", row["hold"] not in (None, UNKNOWN)), ("CRITICAL_UNREPORTED", row["unreported"]),
        ("REVIEW_INTERRUPTED", row["review"] == "STARTED"), ("CORRECTION", row["correction"] not in (None, UNKNOWN))) if on]


def _audit(found, baseline, copy, anchor_ok):
    """외부 순번과 사본의 끝을 비교한다. 유실 행 수는 최소값이며 사라진 내용은 알 수 없다."""
    result = dict(baseline=baseline and baseline["count"], copy=copy["sequence"])
    if not copy["chain_ok"] or not anchor_ok:
        found.add("AUDIT_MISMATCH", None, "AUDIT_ANCHOR")
        return dict(result, status="MISMATCH")
    if baseline is None:
        return dict(result, status="NO_BASELINE")
    lost = baseline["count"] - copy["sequence"]
    if lost > 0:
        found.add("AUDIT_TAIL_MISSING", None, "AUDIT_ANCHOR", count=lost)
        return dict(result, status="TAIL_MISSING", lost=lost)
    if lost < 0:
        found.add("AUDIT_APPENDED", None, "AUDIT_ANCHOR", count=-lost)
        return dict(result, status="APPENDED")
    return dict(result, status="MATCH")


def compare(db: Connection, evidence: dict) -> tuple[dict, dict]:
    """(사본, 판정). 봉인본과 작업본이 같은 계산을 쓴다."""
    validate(evidence)
    baseline = evidence.get("audit")
    if baseline is not None:
        parse(json.dumps({"count": baseline["count"], "last_hash": baseline["last_hash"]}))
    copy = read_copy(db)
    return copy, reconcile(evidence, copy, baseline is None or anchored(db, baseline))


def run(engine, evidence: dict) -> dict:
    with transaction(engine) as db:
        # 여러 표와 감사 체인을 같은 시점에서 읽는다.
        db.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        require_sealed(db)
        return compare(db, evidence)[1]


def main() -> int:
    engine = create_engine("postgresql+psycopg://", hide_parameters=True)
    try:
        evidence = json.load(sys.stdin)
        print(json.dumps(run(engine, evidence)))
    except RestoreStop as stop:
        print(f"HOLD_EXCEL: {stop}", file=sys.stderr)
        return 1
    except (KeyError, TypeError, ValueError, AttributeError):
        # 근거의 값이 예외 문구에 들어갈 수 있다.
        print("HOLD_EXCEL: INVALID_EVIDENCE", file=sys.stderr)
        return 1
    except Exception as error:
        print(f"HOLD_EXCEL: {type(error).__name__}", file=sys.stderr)
        return 1
    finally:
        engine.dispose()
    return HELD


if __name__ == "__main__":
    raise SystemExit(main())
