"""합성 복원 리허설 전용. 검증 작업본 W를 앱에 열기 전에, 봉인본 E의 대조 결과와 같은 범위만 업무를 허용한다.

막을 회차를 손으로 적지 않는다. 표준입력의 {"evidence": 근거, "report": E의 대조 출력}을 받아 W에서 같은 대조를 다시 하고,
결과가 전부 같을 때만 목록을 만든다. W는 만들 때부터 닫혀 있고, 관문이 저장된 것을 확인한 뒤에만 열린다.
"""

import json
import sys

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.pool import NullPool

from app.kernel.database import transaction
from scripts.restore_reconcile import FIELDS, UNKNOWN, _row, compare, validate
from scripts.restore_seal import DATABASE, RestoreStop, check_copy, require_target


# 복원점 뒤가 유실됐거나 옛 버전이면 언제나 남는 한계다. 나머지 공백은 근거를 보완하기 전에는 열지 않는다.
KNOWN_GAPS = {"AUDIT_TAIL_UNEXPLAINED", "STOP_LEDGER_UNCORROBORATED", UNKNOWN}
# 회차에 붙지 않아도 어느 회차가 미해결인지 정하는 데 지장이 없는 차이. 그 밖에는 어느 회차인지 모르는 차이다.
NOT_RECEIPT = {"AUDIT_TAIL_MISSING", "UNSUPPORTED_CHANGED", "ACCOUNT_REVERTED", "ACCOUNT_MISSING", "ACCOUNT_EXTRA"}

# 앱 버전과 무관하게 막는다. 문구에 값이 없고 DETAIL도 만들지 않는다. 확인된 회차만 종결할 수 있다.
GATE = """
CREATE SCHEMA restore_gate;
REVOKE ALL ON SCHEMA restore_gate FROM PUBLIC;
CREATE TABLE restore_gate.receipts (id uuid PRIMARY KEY, closable boolean NOT NULL);
CREATE TABLE restore_gate.lost (id uuid PRIMARY KEY REFERENCES restore_gate.receipts, chart_no text NOT NULL,
    patient_name text NOT NULL, received_date date NOT NULL, report_ref text NOT NULL, exam_kinds jsonb NOT NULL);
CREATE FUNCTION restore_gate.check_case() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.checked_at IS NOT NULL OR NOT EXISTS (
                SELECT FROM restore_gate.lost r JOIN public.patients p ON p.chart_no = r.chart_no AND p.name = r.patient_name
                WHERE r.id = NEW.id AND p.id = NEW.patient_id AND r.received_date = NEW.received_date
                  AND r.report_ref = NEW.report_ref AND r.exam_kinds @> NEW.exam_kinds AND NEW.exam_kinds @> r.exam_kinds) THEN
            RAISE EXCEPTION 'RESTORE_INTAKE_BLOCKED' USING ERRCODE = 'check_violation';
        END IF;
    ELSIF (NEW.id, NEW.patient_id, NEW.received_date, NEW.exam_kinds)
            IS DISTINCT FROM (OLD.id, OLD.patient_id, OLD.received_date, OLD.exam_kinds) THEN
        RAISE EXCEPTION 'RESTORE_TARGET_FIXED' USING ERRCODE = 'check_violation';
    ELSIF (NEW.checked_at, NEW.checked_by) IS DISTINCT FROM (OLD.checked_at, OLD.checked_by)
            AND NOT EXISTS (SELECT FROM restore_gate.receipts WHERE id = NEW.id AND closable) THEN
        RAISE EXCEPTION 'RESTORE_CLOSE_BLOCKED' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;
CREATE FUNCTION restore_gate.no_intake() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
    RAISE EXCEPTION 'RESTORE_INTAKE_BLOCKED' USING ERRCODE = 'check_violation';
END $$;
CREATE FUNCTION restore_gate.check_result() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
    IF NOT EXISTS (SELECT FROM restore_gate.receipts WHERE id = NEW.exam_id AND closable) THEN
        RAISE EXCEPTION 'RESTORE_CLOSE_BLOCKED' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER restore_gate BEFORE INSERT OR UPDATE ON public.lab_cases
    FOR EACH ROW EXECUTE FUNCTION restore_gate.check_case();
CREATE TRIGGER restore_gate BEFORE INSERT ON public.exams FOR EACH ROW EXECUTE FUNCTION restore_gate.no_intake();
CREATE TRIGGER restore_gate BEFORE INSERT OR UPDATE ON public.exam_results
    FOR EACH ROW EXECUTE FUNCTION restore_gate.check_result();
"""


def decide(evidence: dict, report: dict, found: dict) -> dict:
    """(회차별 종결 허용, 보충 허용, 미확인 유실). 추정으로 채우지 않는다."""
    if json.loads(json.dumps(found)) != report:
        raise RestoreStop("RESTORE_REPORT_MISMATCH")
    receipts = found["receipts"]
    if (not receipts or set(found["coverage"]["gaps"]) - KNOWN_GAPS
            or any(row["code"] not in NOT_RECEIPT and row["id"] not in receipts
                   # 접수된 적 없는 원의뢰는 사본의 어느 회차에도 해당하지 않는다.
                   and not (row["code"] == "MISSING_IN_COPY" and row["sources"] == ["ORDER"] and "#" not in row["id"])
                   for row in found["findings"])):
        raise RestoreStop("RESTORE_EVIDENCE_INSUFFICIENT")
    closable = {key: row["in_copy"] and not row["pending"] and not row["findings"] for key, row in receipts.items()}
    absent = {key for key, row in receipts.items() if not row["in_copy"]}
    known, supplement = evidence["state"]["receipts"], []
    for row in (_row(row, seq=True) for row in evidence["intakes"]):
        # 차트·날짜·검사만으로는 허용하지 않는다. 원접수의 이름이 있고, 장애 전에 저장됐던 같은 회차여야 한다.
        if (row["id"] in absent and row["id"] in known and row["kind"] == "LAB" and row.get("patient_name")
                and "DUPLICATE_KEY" not in receipts[row["id"]]["findings"]
                and all(row[name] == (sorted(known[row["id"]][name]) if name == "exam_kinds" else known[row["id"]][name])
                        for name in FIELDS)):
            supplement.append(row)
    return dict(closable=closable, supplement=supplement, unconfirmed=len(absent) - len(supplement))


def _counts(db: Connection) -> dict:
    return dict(db.execute(text("""SELECT
        (SELECT count(*) FROM restore_gate.receipts WHERE closable) AS closable,
        (SELECT count(*) FROM restore_gate.receipts WHERE NOT closable) AS blocked,
        (SELECT count(*) FROM restore_gate.lost) AS supplement""")).mappings().one())


def install(db: Connection, decision: dict) -> dict:
    db.exec_driver_sql(GATE)
    for key, closable in decision["closable"].items():
        db.execute(text("INSERT INTO restore_gate.receipts VALUES (:id, :closable)"), dict(id=key, closable=closable))
    for row in decision["supplement"]:
        db.execute(text("INSERT INTO restore_gate.lost VALUES (:id, :chart_no, :patient_name, :date, :report_ref, "
                        "CAST(:exam_kinds AS jsonb))"), {**row, "exam_kinds": json.dumps(row["exam_kinds"])})
    # 넘긴 건수가 아니라 저장된 건수를 다시 센다. 사본의 모든 회차가 목록에 있어야 한다.
    counts = dict(_counts(db), unconfirmed=decision["unconfirmed"])
    unlisted = db.scalar(text("""SELECT count(*) FROM (SELECT id FROM public.lab_cases UNION ALL SELECT id FROM public.exams) c
        WHERE NOT EXISTS (SELECT FROM restore_gate.receipts r WHERE r.id = c.id)"""))
    if (unlisted or counts["closable"] + counts["blocked"] != len(decision["closable"])
            or counts["closable"] != sum(decision["closable"].values()) or counts["supplement"] != len(decision["supplement"])):
        raise RestoreStop("GATE_COUNT_MISMATCH")
    return counts


def gate_faults(db: Connection, counts: dict) -> list[str]:
    """관문이 저장된 그대로 켜져 있는지 카탈로그에서 다시 본다."""
    triggers = {f"{name} {definition}": enabled for name, definition, enabled in db.execute(text("""
        SELECT tgrelid::regclass::text, pg_get_triggerdef(oid), tgenabled::text FROM pg_trigger WHERE tgname = 'restore_gate'"""))}
    wanted = {f"{table} CREATE TRIGGER restore_gate BEFORE {when} ON public.{table} FOR EACH ROW EXECUTE FUNCTION "
              f"restore_gate.{function}()" for table, when, function in (
                  ("lab_cases", "INSERT OR UPDATE", "check_case"), ("exams", "INSERT", "no_intake"),
                  ("exam_results", "INSERT OR UPDATE", "check_result"))}
    bodies = db.scalars(text("SELECT prosrc FROM pg_proc WHERE pronamespace = to_regnamespace('restore_gate')")).all()
    checks = {
        "GATE_TRIGGER": set(triggers) != wanted or set(triggers.values()) != {"O"},
        "GATE_FUNCTION": len(bodies) != 3 or not all(f"$${body}$$" in GATE for body in bodies),
        "GATE_LIST": _counts(db) != {name: counts[name] for name in ("closable", "blocked", "supplement")},
        # 트리거를 건너뛰게 하거나 읽기 전용을 덮는 설정이 남아 있으면 안 된다.
        "GATE_SETTING": db.scalar(text("SELECT EXISTS (SELECT FROM pg_db_role_setting WHERE setrole <> 0 "
                                       "OR setconfig <> ARRAY['default_transaction_read_only=on'])")),
    }
    return [code for code, failed in checks.items() if failed]


def _protected(db: Connection, counts: dict, *, closed: bool) -> None:
    require_target(db, "w")
    check_copy(db, closed=closed)
    if faults := gate_faults(db, counts):
        raise RestoreStop("GATE_NOT_PROTECTED: " + ",".join(faults))


def gate(admin: Engine, raw: str) -> dict:
    """W는 만들 때부터 닫혀 있다. 어느 단계에서 멈추거나 끊겨도 마지막 커밋 전에는 닫힌 상태가 그대로다.

    1) 닫힌 채로 관문을 저장하고 2) 새 연결에서 저장된 보호를 확인한 거래만 닫힘을 푼다. 실패를 되돌리는 명령은 없다."""
    with admin.connect() as db:
        require_target(db, "w")
        version = check_copy(db, closed=True)
        if db.scalar(text("SHOW default_transaction_read_only")) != "on":
            raise RestoreStop("WORK_COPY_NOT_CLOSED")  # 역할 설정이 DB 설정을 덮었다.
        if db.scalar(text("SELECT to_regnamespace('restore_gate') IS NOT NULL")):
            raise RestoreStop("GATE_PRESENT")
    value = json.loads(raw)
    validate(value["evidence"])
    with transaction(admin) as db:
        db.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ WRITE")
        require_target(db, "w")
        _, found = compare(db, value["evidence"])
        counts = install(db, decide(value["evidence"], value["report"], found))
    unlock(admin, counts)
    # 열렸어도 확인하지 못한 범위는 그대로다. 재개 근거가 아니다.
    return dict(status="GATED", version=version, limits=found["coverage"]["gaps"], **counts)


def unlock(admin: Engine, counts: dict) -> None:
    with transaction(admin) as db:
        db.exec_driver_sql("SET TRANSACTION READ WRITE")
        _protected(db, counts, closed=True)
        db.exec_driver_sql(f"ALTER DATABASE {DATABASE} RESET default_transaction_read_only")
    with admin.connect() as db:
        _protected(db, counts, closed=False)


def main() -> None:
    engine = create_engine("postgresql+psycopg://", hide_parameters=True, poolclass=NullPool)
    try:
        print(json.dumps(gate(engine, sys.stdin.read())))
    except RestoreStop as stop:
        raise SystemExit(f"RESTORE_STOPPED ({stop})") from None
    except (KeyError, TypeError, ValueError, AttributeError):
        raise SystemExit("RESTORE_STOPPED (INVALID_EVIDENCE)") from None
    except Exception as error:
        # 예외 원문에는 SQL·접속 정보·근거 값이 있을 수 있다.
        raise SystemExit(f"RESTORE_STOPPED ({type(error).__name__})") from None


if __name__ == "__main__":
    main()
