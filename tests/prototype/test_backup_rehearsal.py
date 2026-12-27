"""세 장부 독립 대조와 장애 후 재개 조건의 합성 대조군."""

from datetime import date, datetime
from types import SimpleNamespace

import pytest

from app.modules.endoscopy_pathology.ledger_db import MemoryStore
from app.modules.endoscopy_pathology.manual_dashboard import ManualDashboardService
from scripts.backup_check import ORIGINAL, check_corrections, check_handoffs, check_owners, check_rows, check_triggers
from scripts.prepare_db import GUARDS, TABLES
from scripts.backup_recovery import (
    RecoveryClock, can_resume, check_supplement_audit, confirm_supplement, coverage_holds, rehearse_cutover, review_clo,
)
from scripts import backup_recovery, backup_recovery_trials, role_smoke
from ledger_helpers import period_book


@pytest.mark.parametrize("index", range(3))
def test_correction_history_missing_or_wrong_actor(index):
    rows = [(1, 1, "CANCEL", "REGISTER", "lab-review"), (2, 2, "TAKEOVER", "STOP", "lab-report"),
            (3, 3, "RECHECK", "ORDER", "lab-report")]
    check_corrections(rows)
    with pytest.raises(ValueError, match="CORRECTION_HISTORY_MISMATCH"):
        check_corrections(rows[:index] + rows[index + 1:])
    rows[index] = (*rows[index][:-1], "other")
    with pytest.raises(ValueError, match="CORRECTION_HISTORY_MISMATCH"):
        check_corrections(rows)


@pytest.mark.parametrize("index", [0, 2, 4, 6, 7, 8, 9, 10, 11, 12, 13, 14])
def test_same_omission_in_both_copies_still_fails(index):
    before = ORIGINAL[:index] + ORIGINAL[index + 1:]
    restored = tuple(reversed(before))
    check_rows(restored, before)
    with pytest.raises(ValueError, match="INTAKE_MISMATCH"):
        check_rows(restored)


@pytest.mark.parametrize("changed", ["r", "i", "S", "function"])
def test_same_wrong_owner_in_both_copies_is_not_accepted(changed):
    objects = [("r", table) for table in TABLES.split(", ") + ["future_table"]]
    objects.extend([("i", "ix_access_logs_at"), ("S", "future_table_id_seq"),
                    *(("function", name + "()") for name in (*GUARDS, "future_function"))])
    check_owners([(kind, name, "nexus_migrator") for kind, name in objects])
    wrong = [(kind, name, "backup_demo" if kind == changed else "nexus_migrator") for kind, name in objects]
    with pytest.raises(ValueError, match="PUBLIC_OBJECT_OWNER_MISMATCH"):
        check_owners(wrong)


@pytest.mark.parametrize("index, column, wrong", [
    *((i, *change) for i in range(16) for change in ((None, None), (2, 19), (3, "D"), (3, "R"), (4, False), (5, False))),
    *((i, *change) for i in (16, 17) for change in ((None, None), (2, 23), (3, "D"), (3, "R"), (4, True))),
])
def test_append_only_trigger_missing_wrong_definition_disabled_or_wrong_function(index, column, wrong):
    tables = ("access_logs", "access_log_reviews", "permission_history", "ledger_exports", "lab_orders", "lab_holds", "form_events", "correction_events")
    rows = [(table, f"{table}_{suffix}", flags, "O", True, True) for table in tables
            for suffix, flags in (("no_update", 27), ("no_truncate", 34))]
    rows += [("lab_cases", "lab_cases_held_no_close", 19, "O", False, False),
             ("lab_holds", "lab_holds_lock_case", 7, "O", False, True)]
    check_triggers(rows)
    if column is None:
        rows.pop(index)
    else:
        row = list(rows[index])
        row[column] = wrong
        rows[index] = tuple(row)
    with pytest.raises(ValueError, match="APPEND_ONLY_TRIGGER_MISMATCH"):
        check_triggers(rows)


@pytest.mark.parametrize("column, changed", [
    (1, "T-9999"), (2, "2026-11-01"), (3, "CLOSED"), (4, None), (5, "2026-11-05"),
])
def test_same_count_wrong_key_date_or_state_fails(column, changed):
    row = list(ORIGINAL[0])
    row[column] = changed
    with pytest.raises(ValueError, match="INTAKE_MISMATCH"):
        check_rows([tuple(row), *ORIGINAL[1:]])


def test_duplicate_cannot_replace_missing_row():
    with pytest.raises(ValueError, match="INTAKE_MISMATCH"):
        check_rows([ORIGINAL[1], *ORIGINAL[1:]])


@pytest.mark.parametrize("counts", [(3, 1), (2, 2), (1, 2)])
def test_identical_copies_with_wrong_bottle_counts_fail_even_when_total_matches(counts):
    before = [(*ORIGINAL[i][:6], count, None) for i, count in enumerate(counts)] + list(ORIGINAL[2:])
    restored = list(before)
    check_rows(restored, before)
    with pytest.raises(ValueError, match="INTAKE_MISMATCH"):
        check_rows(restored)


def test_both_copies_must_preserve_empty_reference_on_pending_lab():
    wrong = [(*row[:-1], "TEST-UNEXPECTED") if row[1] == "T-3001" else row for row in ORIGINAL]
    check_rows(list(wrong), wrong)
    with pytest.raises(ValueError, match="INTAKE_MISMATCH"):
        check_rows(wrong)


@pytest.mark.parametrize("totals", [(1, 3, 1, 2), (1, 2, 1, 3), (1, 3, 1, 3), (2, 2, 1, 2)])
def test_handoff_header_and_linked_totals_must_match_original(totals):
    check_handoffs([(1, 2, 1, 2)])
    with pytest.raises(ValueError, match="HANDOFF_TOTAL_MISMATCH"):
        check_handoffs([totals])


def test_cutover_holds_normal_save_before_last_check_and_late_excel_row():
    rehearse_cutover()


@pytest.mark.parametrize("restore_first", [True, False])
def test_reconcile_earlier_boundary_and_cutover_sequence(restore_first):
    early, later, outage = (datetime(2026, 11, 5, hour) for hour in (9, 10, 11))
    bounds = dict(restored_at=early if restore_first else later, confirmed_at=later if restore_first else early,
                  outage_at=outage, final_sequence=4)
    before = [(1, early, "접수", "T-4001"), (2, later, "미확정", "T-4002")]
    after = [(3, outage, "회신", "T-4001"), (4, outage, "정정", "T-4001")]
    events = before + after
    assert not coverage_holds(events, before, after, **bounds)
    for i in range(len(events)):
        reviewed = events[:i] + events[i + 1:]
        holds = coverage_holds(events, [e for e in reviewed if e[1] < outage],
                              [e for e in reviewed if e[1] >= outage], **bounds)
        assert not can_resume(unresolved=holds, operator="합성입력", reviewer="합성검토", rechecked=True, approved=True)
    # 원기록과 대조표가 함께 3번까지만 보아도 독립적으로 확정한 마감 순번에서 걸린다.
    assert coverage_holds(events[:-1], before, after[:-1], **bounds)
    assert coverage_holds(events, before, [after[0], (4, outage, "취소", "T-4001")], **bounds)


AUDIT_ROW = (11, "synthetic_supplement", "T-3002", "CREATE", "합성직원ID", "backup-check", 1, "OK")


@pytest.mark.parametrize("column, wrong", [
    (0, 12), (1, "other"), (2, "T-3001"), (3, "VIEW"), (4, "합성다른직원ID"),
    (5, "other"), (6, 2), (6, None), (7, "FAILED"),
])
def test_appended_audit_must_describe_the_supplement(column, wrong):
    check_supplement_audit([AUDIT_ROW], 10, "합성직원ID")
    row = list(AUDIT_ROW)
    row[column] = wrong
    with pytest.raises(ValueError, match="SUPPLEMENT_AUDIT_MISMATCH"):
        check_supplement_audit([tuple(row)], 10, "합성직원ID")


@pytest.mark.parametrize("rows", [[], [AUDIT_ROW, (12, *AUDIT_ROW[1:])]])
def test_supplement_audit_requires_exactly_one_new_record(rows):
    with pytest.raises(ValueError, match="SUPPLEMENT_AUDIT_MISMATCH"):
        check_supplement_audit(rows, 10, "합성직원ID")


def test_matching_clo_excel_and_app_can_both_omit_october_carryover():
    service = ManualDashboardService(clock=RecoveryClock(), store=MemoryStore())
    day = date(2026, 11, 5)
    case = service.register("CLO", "T-2002", "합성씨엘오나", day, sex="M")
    service.receive(case, "", "+", "")
    book = period_book("clo", [[day, "T-2002", "합성씨엘오나", "M", "+"]])
    result = service.reconcile(book, "clo", date(2026, 10, 31), day)
    assert result["same_total"] == 1 and not result["incomplete"]
    assert result["new_total"] == result["missing_total"] == result["difference_total"] == 0
    with pytest.raises(ValueError, match="INTAKE_MISMATCH"):
        check_rows([ORIGINAL[3]], [row for row in ORIGINAL if row[0] == "CLO"])


def test_manual_exceptions_do_not_overwrite_cancel_or_insert():
    store = MemoryStore()
    service = ManualDashboardService(clock=RecoveryClock(), store=store)
    service.register("CLO", "T-2001", "합성씨엘오가", date(2026, 10, 31), sex="F")
    service.register("CLO", "T-2002", "합성씨엘오나", date(2026, 11, 5), sex="M")
    before = store.entries()
    assert len(review_clo(service)) == 4
    assert store.entries() == before


@pytest.mark.parametrize("intake, excel", [(False, True), (True, False), (False, False)])
def test_empty_lookup_alone_never_authorizes_supplement(intake, excel):
    with pytest.raises(ValueError, match="UNCONFIRMED_SUPPLEMENT"):
        confirm_supplement([], intake_verified=intake, excel_verified=excel)


@pytest.mark.parametrize("chart, ref", [("T-3002", ""), ("T-3003", "TEST-RECOVERY-02")])
def test_recheck_holds_possible_duplicate_even_after_manual_confirmation(chart, ref):
    case = SimpleNamespace(record=SimpleNamespace(chart_no=chart, report_ref=ref))
    with pytest.raises(ValueError, match="DUPLICATE_SUPPLEMENT"):
        confirm_supplement([case], intake_verified=True, excel_verified=True)


@pytest.mark.parametrize("holds, reviewer, approved, expected", [
    (["원일자 보류"], "합성검토", True, False),
    ([], "", True, False),
    ([], "합성입력", True, False),
    ([], "합성검토", False, False),
    ([], "합성검토", True, True),
])
def test_resume_requires_resolution_second_person_and_approval(holds, reviewer, approved, expected):
    assert can_resume(unresolved=holds, operator="합성입력", reviewer=reviewer,
                      rechecked=True, approved=approved) is expected
    assert not can_resume(unresolved=holds, operator="합성입력", reviewer=reviewer,
                          rechecked=False, approved=approved)


@pytest.mark.parametrize("entry", [
    backup_recovery.main, backup_recovery_trials.main, role_smoke.restore_roles, role_smoke.probe_triggers,
])
@pytest.mark.parametrize("key, value", [
    ("CORIOPS_BACKUP_REHEARSAL", "0"), ("PGHOST", "source"), ("PGDATABASE", "coriops_backup_demo"),
])
def test_restore_guards_before_connecting(monkeypatch, entry, key, value):
    monkeypatch.setenv("CORIOPS_BACKUP_REHEARSAL", "1")
    monkeypatch.setenv("PGHOST", "restore")
    database = "trial_supplement_restore_test" if entry is backup_recovery.main else "coriops_restore_test"
    monkeypatch.setenv("PGDATABASE", database)
    monkeypatch.setenv("PGUSER", "nexus_app")
    monkeypatch.setenv(key, value)
    with pytest.raises(SystemExit, match="SYNTHETIC_RESTORE_DB_REQUIRED"):
        entry()


@pytest.mark.parametrize("chart", ["T-3101", "T-3102", "T-3103", "T-3104"])
@pytest.mark.parametrize("field", ["id", "report_ref", "items", "reviewed_by", "reviewed_at", "critical_reported_at",
                                   "critical_reported_by", "version", "review_history", "stage", "checked_at"])
def test_lab_independent_register_rejects_same_corruption_before_and_after(chart, field):
    from scripts.backup_lab_check import check_receipt, expected

    row, audit = expected(chart)
    check_receipt(chart, row, audit)
    row[field] = None if row[field] is not None else "unexpected"
    with pytest.raises(ValueError, match="LAB_REVIEW_MISMATCH"):
        check_receipt(chart, row, audit)


@pytest.mark.parametrize("closed", [False, True])
def test_lab_audit_omission_and_wrong_report_count(closed):
    from scripts.backup_lab_check import check_receipt, expected

    row, audit = expected("T-3103", closed)
    check_receipt("T-3103", row, audit, closed)
    with pytest.raises(ValueError, match="LAB_AUDIT_MISMATCH"):
        check_receipt("T-3103", row, audit[:-1], closed)
    audit[3] = (*audit[3][:4], 2, "OK")
    with pytest.raises(ValueError, match="LAB_AUDIT_MISMATCH"):
        check_receipt("T-3103", row, audit, closed)


def test_supplement_refuses_baseline_restore_before_connecting(monkeypatch):
    monkeypatch.setenv("CORIOPS_BACKUP_REHEARSAL", "1")
    monkeypatch.setenv("PGHOST", "restore")
    monkeypatch.setenv("PGDATABASE", "coriops_restore_test")
    with pytest.raises(SystemExit, match="SYNTHETIC_RESTORE_DB_REQUIRED"):
        backup_recovery.main()


@pytest.mark.parametrize("chart", ["T-3105", "T-3106"])
@pytest.mark.parametrize("key", ["hold_reason", "held_at", "held_by", "hold_version"])
def test_missing_hold_evidence_is_not_accepted(chart, key):
    from scripts.backup_lab_check import check_receipt, expected

    row, audit = expected(chart)
    later, later_audit = expected(chart, closed=True)
    if chart == "T-3106":
        assert later[key] == row[key] and row["stage"] == "CRITICAL_PENDING" and later["stage"] == "HOLD"
        assert row["correction_pending"] and later["correction_pending"] and later_audit[:-1] == audit
    else:
        assert (later, later_audit) == (row, audit)
    with pytest.raises(ValueError, match="LAB_REVIEW_MISMATCH"):
        check_receipt(chart, {**row, key: None}, audit)
    with pytest.raises(ValueError, match="LAB_AUDIT_MISMATCH"):
        check_receipt(chart, row, audit[:-1])


def test_correction_register_rejects_swapped_and_extra_rows():
    from scripts.backup_corrections import expected_rows, negative_controls, verify_rows

    rows = expected_rows()
    assert verify_rows(list(reversed(rows))) == 7
    assert negative_controls(rows) == 10
    for index in range(len(rows)):
        with pytest.raises(ValueError, match="CORRECTION_KEY_MISMATCH"):
            verify_rows(rows[:index] + rows[index + 1:])
        with pytest.raises(ValueError, match="CORRECTION_KEY_MISMATCH"):
            verify_rows(rows + [rows[index]])


@pytest.mark.parametrize("chart, version, stage, starts", [
    ("T-3107", 6, "CRITICAL_PENDING", 1),
    ("T-3108", 8, "REVIEW_PENDING", 2),
    ("T-3109", 7, "CRITICAL_PENDING", 2),
])
def test_held_interrupted_register(chart, version, stage, starts):
    from scripts.backup_lab_check import check_receipt, expected

    row, audit = expected(chart)
    assert row["version"] == version and row["stage"] == stage
    assert row["reviewed_at"] is row["critical_reported_at"] is None
    assert sum(e["action"] == "REVIEW_STARTED" for e in row["review_history"]) == starts
    for change in ({"stage": "HOLD"}, {"correction_pending": False}, {"hold_version": None}):
        with pytest.raises(ValueError, match="LAB_REVIEW_MISMATCH"):
            check_receipt(chart, {**row, **change}, audit)
    for confirmed, closed in ((True, False), (False, True)):
        after, logs = expected(chart, closed, resumed=confirmed)
        assert after["version"] == version + (2 if closed else 1)
        assert after["stage"] == ("HOLD" if closed else "CRITICAL_PENDING")
        assert after["correction_pending"] and after["hold_version"] == row["hold_version"]
        assert after["review_history"][:len(row["review_history"])] == row["review_history"]
        assert logs[:len(audit)] == audit


def test_boolean_is_not_integer_evidence():
    from scripts.backup_corrections import expected_rows, verify_rows
    from scripts.backup_lab_check import check_receipt, expected

    rows = expected_rows()
    rows[0][4][2] = False
    with pytest.raises(ValueError, match="CORRECTION_DATA_MISMATCH"):
        verify_rows(rows)
    row, audit = expected("T-3107")
    row["items"][1]["critical"] = 1
    with pytest.raises(ValueError, match="LAB_REVIEW_MISMATCH"):
        check_receipt("T-3107", row, audit)
