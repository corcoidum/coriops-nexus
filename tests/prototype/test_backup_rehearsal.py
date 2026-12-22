"""세 장부 독립 대조와 장애 후 재개 조건의 합성 대조군."""

from datetime import date
from types import SimpleNamespace

import pytest

from app.modules.endoscopy_pathology.ledger_db import MemoryStore
from app.modules.endoscopy_pathology.manual_dashboard import ManualDashboardService
from scripts.backup_check import ORIGINAL, check_rows
from scripts.backup_recovery import RecoveryClock, can_resume, confirm_supplement, review_clo
from scripts import backup_recovery, role_smoke
from ledger_helpers import period_book


@pytest.mark.parametrize("index", [0, 2, 4])
def test_same_omission_in_both_copies_still_fails(index):
    before = ORIGINAL[:index] + ORIGINAL[index + 1:]
    restored = tuple(reversed(before))
    check_rows(restored, before)
    with pytest.raises(ValueError, match="INTAKE_MISMATCH"):
        check_rows(restored)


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


@pytest.mark.parametrize("entry", [backup_recovery.main, role_smoke.restore_roles])
@pytest.mark.parametrize("key, value", [
    ("CORIOPS_BACKUP_REHEARSAL", "0"), ("PGHOST", "source"), ("PGDATABASE", "coriops_backup_demo"),
])
def test_restore_guards_before_connecting(monkeypatch, entry, key, value):
    monkeypatch.setenv("CORIOPS_BACKUP_REHEARSAL", "1")
    monkeypatch.setenv("PGHOST", "restore")
    monkeypatch.setenv("PGDATABASE", "coriops_restore_test")
    monkeypatch.setenv(key, value)
    with pytest.raises(SystemExit, match="SYNTHETIC_RESTORE_DB_REQUIRED"):
        entry()
