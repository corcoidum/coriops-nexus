"""4A: 복원본 대조의 판정 이유와 봉인·준비의 거부. 실제 접속 규칙과 구버전은 restore_rehearsal이 확인한다."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from io import StringIO
import json

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.kernel.access_log import AccessLogger
from app.kernel.database import transaction
from scripts import restore_reconcile
from scripts.prepare_db import SchemaStop, prepare
from scripts.restore_gate import decide, gate_faults, install
from scripts.restore_reconcile import NOT_COMPARED, UNKNOWN, read_copy, reconcile, review_state
from scripts.restore_seal import RestoreStop, access_rules, check_copy, require_target, seal_faults
import test_auth_access_log as auth
import test_intake_handoff as intake
import test_lab_hold_guard as guard


engine, clean, clock, parts, logged = auth.engine, auth.clean, auth.clock, auth.parts, intake.logged
A, B = "00000000-0000-4000-8000-00000000000a", "00000000-0000-4000-8000-00000000000b"
C = "00000000-0000-4000-8000-00000000000c"
UNDECIDED = ["RESUME_POLICY_UNDECIDED"]


def at(hour):
    return f"2026-11-05T{hour:02}:00:00+09:00"


def case(**changes):
    return dict(dict(kind="LAB", chart_no="T-4A01", date="2026-11-05", report_ref="", exam_kinds=["일반검진6종"], version=3,
                     closed=False, hold=None, unreported=False, review="CONFIRMED", correction=None), **changes)


def copy_of(**receipts):
    """같은 차트·같은 날의 두 회차. 접수번호만 다르다."""
    rows = {A: case(report_ref="TEST-LAB-A", **receipts.get("a", {})), B: case(report_ref="TEST-LAB-B", **receipts.get("b", {}))}
    held = [row for row in rows.values() if row["hold"]]
    return dict(receipts=rows, schema="0011_lab_hold_guard", tail="0" * 64, accounts={}, sessions={}, tasks="-", sequence=9, chain_ok=True,
                orders={key: dict({name: row[name] for name in restore_reconcile.FIELDS}, id=key) for key, row in rows.items()},
                audited=dict(lab_entry=2, lab_check=sum(row["closed"] for row in rows.values()), lab_hold=len(held)),
                links=[["EXACT", key] for key, row in rows.items() if row["hold"]])


def evidence_for(copy):
    """사본과 어긋나지 않는 근거. 시험마다 한 곳만 바꾼다. 업무 8~9시, 복원점 10시, 장애 12시, 마감 14시다."""
    documents = [dict({name: row[name] for name in restore_reconcile.FIELDS}, id=key) for key, row in copy["receipts"].items()]
    held = [(key, row["hold"][0]) for key, row in copy["receipts"].items() if row["hold"]]
    return deepcopy(dict(
        orders=documents, intakes=[dict(row, seq=n, at=at(8)) for n, row in enumerate(documents, 1)],
        stops=[dict(id=key, reason=reason, seq=n, at=at(9)) for n, (key, reason) in enumerate(held, len(documents) + 1)],
        state=dict(copy, at=at(13)), audit=dict(count=copy["sequence"], last_hash="0" * 64, at=at(13)),
        window=dict(register_opened_at=at(7), restored_at=at(10), confirmed_at=at(11), outage_at=at(12), cutover_at=at(14),
                    final_sequence=len(documents) + len(held))))


def judge(value, copy):
    return reconcile(value, copy, True)


def row(*pending, findings=(), in_copy=True, held=()):
    return dict(pending=sorted(pending), findings=list(findings), in_copy=in_copy, hold_sources=list(held))


def codes(found):
    return {(row["code"], row["id"]) for row in found["findings"]}


def test_nothing_pending_and_full_coverage_still_holds_for_the_policy_alone():
    copy = copy_of(b=dict(closed=True, version=4))
    found = judge(evidence_for(copy), copy)
    # 문구 하나가 아니라 비어 있는 이유까지 본다. 남은 이유는 정하지 않은 재개 기준뿐이다.
    assert found["reasons"] == UNDECIDED and found["findings"] == []
    assert found["coverage"] == dict(complete=True, gaps=[]) and found["audit"]["status"] == "MATCH"
    assert found["receipts"] == {key: row() for key in (A, B)}
    assert found["decision"] == "HOLD_EXCEL" and found["not_compared"] == list(NOT_COMPARED)


@pytest.mark.parametrize("state,pending", [
    (dict(hold=["CORRECTION", 4]), ["HOLD"]),
    (dict(unreported=True), ["CRITICAL_UNREPORTED"]),
    (dict(review="STARTED"), ["REVIEW_INTERRUPTED"]),
    (dict(correction=[1, "CANCEL"]), ["CORRECTION"]),
    (dict(hold=["CORRECTION", 4], unreported=True), ["CRITICAL_UNREPORTED", "HOLD"]),
    (dict(hold=["REVIEW_UNKNOWN", 4], unreported=True, review="STARTED", correction=[2, "TAKEOVER"]),
     ["CORRECTION", "CRITICAL_UNREPORTED", "HOLD", "REVIEW_INTERRUPTED"]),
])
def test_matching_pending_state_is_listed_without_a_false_difference(state, pending):
    copy = copy_of(a=state)
    found = judge(evidence_for(copy), copy)
    assert found["findings"] == [] and found["coverage"]["complete"]
    assert found["reasons"] == ["RECEIPTS_PENDING", *UNDECIDED]
    assert found["receipts"] == {A: row(*pending, held=["COPY", "STATE_BASELINE", "STOP_LEDGER"] if "HOLD" in pending else []), B: row()}


@pytest.mark.parametrize("field,wanted,expected", [
    ("hold", ["CORRECTION", 4], "HOLD_MISSING"), ("unreported", True, "CRITICAL_CONFLICT"),
    ("review", "STARTED", "REVIEW_MISMATCH"), ("correction", [1, "CANCEL"], "CORRECTION_BEHIND"),
    ("closed", True, "CLOSE_MISSING"), ("version", 4, "VERSION_BEHIND"),
])
def test_each_lost_state_has_its_own_code_and_stays_on_its_receipt(field, wanted, expected):
    copy = copy_of()
    value = evidence_for(copy)
    value["state"]["receipts"][A][field] = wanted
    found = judge(value, copy)
    assert (expected, A) in codes(found) and found["receipts"][B] == row()
    # 보류가 기준표에만 있으면 중지대장과의 충돌도 함께 알린다. 어느 쪽이 맞는지 고르지 않는다.
    assert found["receipts"][A]["findings"] == [expected, *(["SOURCE_CONFLICT"] if field == "hold" else [])]


def test_hold_lost_after_the_restore_point_is_found_from_the_stop_ledger_alone():
    copy = copy_of()
    value = evidence_for(copy)
    value["stops"] = [dict(id=A, reason="CORRECTION", seq=3, at=at(11))]
    value["window"]["final_sequence"] = 3
    value["state"] = value["audit"] = None
    found = judge(value, copy)
    assert codes(found) == {("HOLD_MISSING", A)}
    # 하나를 찾았다고 나머지 구간을 확인한 것은 아니다.
    assert found["coverage"]["gaps"] == ["AUDIT_BASELINE_MISSING", "STATE_BASELINE_MISSING"]
    assert found["reasons"] == ["COVERAGE_UNKNOWN", "HOLD_MISSING", "RECEIPTS_PENDING", *UNDECIDED]
    assert found["receipts"] == {A: row("HOLD", findings=["HOLD_MISSING"], held=["STOP_LEDGER"]), B: row()}


@pytest.mark.parametrize("known", [False, True], ids=["ledger-only", "with-baselines"])
def test_held_receipt_lost_from_the_copy_stays_pending_once_and_is_marked_absent(known):
    """사본에 있는 회차는 위급 미보고·정정을 그대로 둔 채 보류를 더하고, 사라진 회차는 없다고 표시한다."""
    copy = copy_of(a=dict(unreported=True, correction=[1, "CANCEL"]))
    value = evidence_for(copy)
    # 같은 날 같은 차트의 세 번째 회차. 중지대장에만 있어 접수 내용은 모른다.
    value["stops"] = [dict(id=key, reason="CORRECTION", seq=seq, at=at(11)) for seq, key in enumerate((A, C), 3)]
    value["window"]["final_sequence"] = 4
    if not known:
        value["state"] = value["audit"] = None
    found = judge(value, copy)
    extra = ["SOURCE_CONFLICT"] if known else []
    assert found["receipts"] == {
        A: row("CORRECTION", "CRITICAL_UNREPORTED", "HOLD", findings=["HOLD_MISSING", *extra], held=["STOP_LEDGER"]), B: row(),
        C: row("HOLD", findings=["HOLD_MISSING", *extra], held=["STOP_LEDGER"], in_copy=False)}
    assert not found["coverage"]["complete"] and found["decision"] == "HOLD_EXCEL"
    # 사본은 읽기만 한다. 없는 회차를 만들어 넣지 않는다.
    assert set(copy["receipts"]) == {A, B}


def test_same_hold_in_every_source_is_counted_once():
    copy = copy_of(a=dict(hold=["CORRECTION", 4]))
    value = evidence_for(copy)
    value["stops"].append(dict(value["stops"][0], seq=4))
    value["window"]["final_sequence"] = 4
    found = judge(value, copy)
    assert codes(found) == {("DUPLICATE_KEY", None)} and list(found["receipts"]) == [A, B]
    assert found["receipts"][A] == row("HOLD", held=["COPY", "STATE_BASELINE", "STOP_LEDGER"])


@pytest.mark.parametrize("window,valid", [
    (dict(), True),
    (dict(restored_at=at(12)), True),  # 복원점 = 장애
    (dict(restored_at=at(13), confirmed_at=at(13), outage_at=at(13), cutover_at=at(13)), True),
    (dict(outage_at="2026-11-05T01:00:00+00:00", confirmed_at=at(10)), True),  # 다른 시간대의 같은 10시
    (dict(outage_at="2026-11-05T00:59:59+00:00", confirmed_at=at(9)), False),  # 숫자가 아니라 시각으로 1초 앞
    (dict(outage_at=at(9), confirmed_at=at(9)), False),
    (dict(outage_at=at(10)), False),  # 복원점과 같아도 마지막 확인점보다 앞
    (dict(outage_at=at(15)), False), (dict(restored_at=at(15)), False), (dict(confirmed_at=at(15)), False),
])
def test_window_order_is_checked_in_one_time_base(window, valid):
    copy = copy_of()
    value = evidence_for(copy)
    value["window"].update(window)
    found = judge(value, copy)
    assert found["coverage"]["complete"] is valid and ("WINDOW_INVALID" in found["coverage"]["gaps"]) is not valid


@pytest.mark.parametrize("outage,gap", [(12, "STATE_BASELINE_NOT_AT_OUTAGE"), (9, "WINDOW_INVALID")])
def test_old_baseline_never_passes_by_moving_the_outage(outage, gap):
    """복원점 뒤의 종결이 사라졌는데 기준표도 복원점의 것이다. 차이는 0건이어도 덮은 구간이 아니다."""
    copy = copy_of()
    value = evidence_for(copy)
    value["state"]["at"] = value["audit"]["at"] = at(10)
    value["window"]["outage_at"] = at(outage)
    found = judge(value, copy)
    assert found["findings"] == [] and gap in found["coverage"]["gaps"] and not found["coverage"]["complete"]


@pytest.mark.parametrize("other", ["none", "account", "order", "both"])
def test_unrelated_difference_never_explains_lost_audit_rows(other):
    copy = copy_of()
    copy.update(sequence=177, accounts={C: dict(active=True, roles=["NURSE"], reset=False, changes=1)})
    value = evidence_for(copy)
    value["audit"]["count"] = value["state"]["sequence"] = 268
    expected = {("AUDIT_TAIL_MISSING", None)}
    if other in ("account", "both"):
        value["state"]["accounts"][C]["roles"] = ["ADMIN"]
        expected.add(("ACCOUNT_REVERTED", C))
    if other in ("order", "both"):
        value["orders"].append(dict(value["orders"][0], id=C, report_ref="TEST-LAB-C"))
        expected.add(("MISSING_IN_COPY", C))
    found = judge(value, copy)
    assert codes(found) == expected and found["audit"]["lost"] == 91
    assert found["coverage"] == dict(complete=False, gaps=["AUDIT_TAIL_UNEXPLAINED"])


@pytest.mark.parametrize("section", ["receipts", "accounts", "sessions"])
@pytest.mark.parametrize("key", ["MARKER-T-4A01", "", A.upper(), "{" + A + "}", "urn:uuid:" + A, A.replace("-", "")])
def test_baseline_key_that_is_not_a_plain_uuid_is_refused_without_echo(section, key, monkeypatch, capsys):
    copy = copy_of()
    value = evidence_for(copy)
    monkeypatch.setattr(restore_reconcile, "run", lambda _, evidence: judge(evidence, copy))
    for bad in (False, True):
        if bad:
            value["state"][section][key] = case() if section == "receipts" else {}
        monkeypatch.setattr("sys.stdin", StringIO(json.dumps(value)))
        assert restore_reconcile.main() == (1 if bad else 3)
        printed = capsys.readouterr()
        if bad:
            assert (printed.out, printed.err) == ("", "HOLD_EXCEL: INVALID_EVIDENCE\n")


@pytest.mark.parametrize("change,gap", [
    (lambda v: v.update(orders=None), "ORDERS_MISSING"),
    (lambda v: v.update(stops=None), "REGISTER_MISSING"),
    (lambda v: v["window"].update(final_sequence=3), "REGISTER_SEQUENCE_GAP"),
    (lambda v: v["window"].update(register_opened_at=at(11)), "REGISTER_PERIOD_GAP"),
    (lambda v: v["intakes"][1].update(at=at(15)), "REGISTER_PERIOD_GAP"),
    (lambda v: v["window"].update(cutover_at=at(9)), "WINDOW_INVALID"),
    (lambda v: v["state"].update(at=at(11)), "STATE_BASELINE_NOT_AT_OUTAGE"),
    (lambda v: v["audit"].update(at=at(11)), "AUDIT_BASELINE_NOT_AT_OUTAGE"),
    (lambda v: v["state"].update(sequence=8), "BASELINE_SEQUENCE_MISMATCH"),
    (lambda v: v["audit"].update(count=12), "AUDIT_TAIL_UNEXPLAINED"),
    (lambda v: (v["audit"].update(count=12), v["state"].update(sequence=12)), "AUDIT_TAIL_UNEXPLAINED"),
])
def test_unproven_coverage_is_never_reported_as_no_difference(change, gap):
    copy = copy_of()
    value = evidence_for(copy)
    change(value)
    found = judge(value, copy)
    assert gap in found["coverage"]["gaps"] and not found["coverage"]["complete"]
    assert "COVERAGE_UNKNOWN" in found["reasons"]


@pytest.mark.parametrize("cut", ["orders", "intakes", "state"])
def test_list_cut_before_its_last_receipts_is_never_no_pending(cut):
    """86회차 가운데 뒤쪽 회차가 근거에서 빠져도 사본의 전체 회차 집합과 비교해 드러난다."""
    keys = [f"00000000-0000-4000-8000-{number:012}" for number in range(86)]
    copy = copy_of()
    copy["receipts"] = {key: case(report_ref=f"TEST-LAB-{key[-3:]}") for key in keys}
    copy["receipts"][keys[-1]].update(hold=["CORRECTION", 4], unreported=True)
    copy.update(orders={key: dict({name: row[name] for name in restore_reconcile.FIELDS}, id=key)
                        for key, row in copy["receipts"].items()},
                audited=dict(lab_entry=86, lab_hold=1), links=[["EXACT", keys[-1]]])
    value = evidence_for(copy)
    whole = judge(value, copy)
    assert whole["findings"] == [] and set(whole["receipts"]) == set(keys)
    if cut == "state":
        value["state"]["receipts"] = {key: value["state"]["receipts"][key] for key in keys[:60]}
    else:
        value[cut] = value[cut][:60]
    found = judge(value, copy)
    assert {row["id"] for row in found["findings"] if row["code"] == "ONLY_IN_COPY"} == set(keys[60:])
    assert found["receipts"][keys[-1]]["pending"] == ["CRITICAL_UNREPORTED", "HOLD"]
    assert "RECEIPTS_PENDING" in found["reasons"] and set(found["receipts"]) == set(keys)


def test_evidence_cut_in_the_middle_is_refused(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", StringIO(json.dumps(evidence_for(copy_of()))[:-40]))
    assert restore_reconcile.main() == 1
    printed = capsys.readouterr()
    assert printed.out == "" and printed.err == "HOLD_EXCEL: INVALID_EVIDENCE\n"


def test_missing_uuid_lists_candidates_and_never_links():
    copy = copy_of()
    value = evidence_for(copy)
    value["intakes"][0].update(id=None, report_ref="")
    [row] = judge(value, copy)["findings"]
    assert row == dict(code="AMBIGUOUS_MATCH", id="INTAKE#1", sources=["INTAKE"], candidates=[A, B])


def test_same_chart_and_day_with_different_uuid_is_not_a_duplicate_but_a_reused_uuid_is_reported():
    copy = copy_of()
    value = evidence_for(copy)
    assert judge(value, copy)["findings"] == []
    copy["receipts"][A]["chart_no"] = "T-4A99"
    assert ("UUID_OTHER_TARGET", A) in codes(judge(value, copy))


def test_version_without_the_tables_is_unknown_not_zero():
    copy = copy_of(a=dict(hold=UNKNOWN, correction=UNKNOWN), b=dict(hold=UNKNOWN, correction=UNKNOWN))
    copy.update(orders=None, links=[], audited=dict(lab_entry=2))
    value = evidence_for(copy_of())
    value["state"] = None
    found = judge(value, copy)
    assert UNKNOWN in found["coverage"]["gaps"] and found["findings"] == []


def test_ledger_holds_stay_pending_when_the_version_could_not_record_them():
    """사라진 보류(HOLD_MISSING)와 구분한다. 기준표도 같은 버전이면 서로 충돌로 보지 않는다."""
    copy = copy_of(a=dict(hold=UNKNOWN, correction=UNKNOWN), b=dict(hold=UNKNOWN, correction=UNKNOWN))
    copy.update(orders=None, links=[], audited=dict(lab_entry=2))
    value = evidence_for(copy_of())
    value["state"] = dict(copy, at=at(13))
    value["stops"] = [dict(id=A, reason="CORRECTION", seq=3, at=at(9))]
    value["window"]["final_sequence"] = 3
    found = judge(value, copy)
    assert codes(found) == {("HOLD_NOT_RECORDED", A)} and found["coverage"]["gaps"] == [UNKNOWN, "STOP_LEDGER_UNCORROBORATED"]
    assert found["receipts"] == {A: row("HOLD", findings=["HOLD_NOT_RECORDED"], held=["STOP_LEDGER"]), B: row()}
    assert decide(value, found, found)["closable"] == {A: False, B: True}
    # 대장에서 줄을 빼고 순번까지 다시 매기면 보류는 찾을 수 없다. 확인하지 못했다는 사실은 남는다.
    value["stops"], value["window"]["final_sequence"] = [], 2
    found = judge(value, copy)
    assert found["findings"] == [] and "STOP_LEDGER_UNCORROBORATED" in found["coverage"]["gaps"]
    assert not found["coverage"]["complete"] and found["reasons"] == ["COVERAGE_UNKNOWN", *UNDECIDED]


@pytest.mark.parametrize("change", [dict(patient_name="테스트혈액"), dict(reason=None), dict(seq="3"), dict(id=None), dict(at=None)])
def test_stop_ledger_accepts_only_its_own_fields(change):
    copy = copy_of(a=dict(hold=["CORRECTION", 4]))
    value = evidence_for(copy)
    value["stops"][0].update(change)
    with pytest.raises((RestoreStop, TypeError, AttributeError)):
        judge(value, copy)


def test_older_copy_against_a_newer_baseline_is_not_recorded_instead_of_an_error():
    """0005 사본과 이후 버전의 기준표. 없는 상태를 0건이나 불일치로 바꾸지 않고, 기준표와 대장의 미결은 남긴다."""
    unknown = dict(hold=UNKNOWN, correction=UNKNOWN, review=UNKNOWN)
    copy = copy_of(a=unknown, b=unknown)
    copy.update(orders=None, links=[], audited=dict(lab_entry=2), schema="0005_lab_cases")
    newer = copy_of(a=dict(hold=["CORRECTION", 4], correction=[1, "CANCEL"], review="STARTED", unreported=True))
    value = evidence_for(newer)
    found = judge(value, copy)
    assert found["receipts"][A]["pending"] == ["CORRECTION", "CRITICAL_UNREPORTED", "HOLD", "REVIEW_INTERRUPTED"]
    assert found["receipts"][A]["findings"] == ["CORRECTION_NOT_RECORDED", "CRITICAL_CONFLICT", "HOLD_NOT_RECORDED", "REVIEW_NOT_RECORDED"]
    assert found["receipts"][A]["hold_sources"] == ["STATE_BASELINE", "STOP_LEDGER"]
    assert found["receipts"][B] == row() and found["coverage"]["gaps"] == [UNKNOWN] and found["decision"] == "HOLD_EXCEL"
    # 반대로 기준표가 옛 버전이면 사본의 보류를 지어낸 차이로 보지 않는다.
    older = evidence_for(newer)
    older["state"] = dict(copy, at=at(13))
    assert not {"HOLD_EXTRA", "HOLD_MISMATCH"} & {code for code, _ in codes(judge(older, newer))}
    assert UNKNOWN in judge(older, newer)["coverage"]["gaps"]


def test_hold_written_after_the_outage_is_not_a_conflict_with_the_baseline():
    copy = copy_of()
    value = evidence_for(copy)
    value["stops"] = [dict(id=A, reason="CORRECTION", seq=3, at=at(13))]
    value["window"]["final_sequence"] = 3
    found = judge(value, copy)
    assert codes(found) == {("HOLD_MISSING", A)} and found["coverage"]["complete"]


# ---------- 작업본의 관문

def lost_receipt(**changes):
    """원본의 C가 사본에 없다. 원의뢰와 접수번호는 없고 원접수에 이름이 있다."""
    copy = copy_of()
    value = evidence_for(copy)
    fields = {name: case()[name] for name in restore_reconcile.FIELDS}
    value["intakes"].append({**fields, "id": C, "seq": 3, "at": at(11), "patient_name": "테스트혈액", **changes})
    value["window"]["final_sequence"] = 3
    value["state"]["receipts"][C] = case()
    value["state"]["audited"]["lab_entry"] = 3
    value["state"]["sequence"] = value["audit"]["count"] = 10
    return value, copy


def test_gate_lists_come_from_the_same_comparison():
    value, copy = lost_receipt()
    found = judge(value, copy)
    decision = decide(value, found, found)
    assert decision["closable"] == {A: True, B: True, C: False} and decision["unconfirmed"] == 0
    assert [item["id"] for item in decision["supplement"]] == [C]


@pytest.mark.parametrize("change", [
    lambda row: row.pop("patient_name"), lambda row: row.update(patient_name=""),
])
def test_chart_date_and_kind_alone_never_allow_a_supplement(change):
    value, copy = lost_receipt()
    change(value["intakes"][-1])
    if value["intakes"][-1].get("patient_name") == "":
        with pytest.raises(RestoreStop, match="^INVALID_EVIDENCE$"):
            judge(value, copy)
        return
    found = judge(value, copy)
    decision = decide(value, found, found)
    assert decision["supplement"] == [] and decision["unconfirmed"] == 1 and decision["closable"][C] is False


def test_receipt_that_differs_from_the_baseline_or_was_never_saved_is_not_supplemented():
    value, copy = lost_receipt(chart_no="T-4A77")
    found = judge(value, copy)
    assert decide(value, found, found)["supplement"] == []
    value, copy = lost_receipt(at=at(13))  # 장애 중 종이로만 받은 접수는 유실이 아니라 새 업무다.
    del value["state"]["receipts"][C]
    value["state"]["audited"]["lab_entry"] = 2
    found = judge(value, copy)
    decision = decide(value, found, found)
    assert decision["supplement"] == [] and decision["unconfirmed"] == 1


@pytest.mark.parametrize("change", [
    lambda report: report["receipts"].pop(A), lambda report: report["receipts"].clear(),
    lambda report: report["receipts"][A].update(pending=[]), lambda report: report["findings"].pop(),
    lambda report: report["source"].update(copy="0" * 64), lambda report: report.clear(),
])
def test_edited_or_foreign_report_is_refused(change):
    copy = copy_of(a=dict(unreported=True))
    value = evidence_for(copy)
    value["state"]["receipts"][B]["closed"] = True
    value["state"]["audited"]["lab_check"] = 1
    found = judge(value, copy)
    report = deepcopy(found)
    change(report)
    with pytest.raises(RestoreStop, match="^RESTORE_REPORT_MISMATCH$"):
        decide(value, report, found)
    # 회차 목록이 같아도 다른 사본에서 나온 결과면 지문이 다르다.
    other = judge(value, dict(copy, tail="1" * 64))
    assert other["receipts"] == found["receipts"]
    with pytest.raises(RestoreStop, match="^RESTORE_REPORT_MISMATCH$"):
        decide(value, other, found)


@pytest.mark.parametrize("change", [
    lambda v: v.update(state=None), lambda v: v.update(audit=None), lambda v: v.update(orders=None),
    lambda v: v.update(stops=None), lambda v: v["window"].update(final_sequence=9),
    lambda v: v["window"].update(outage_at=at(9)), lambda v: v["intakes"][0].update(id=None),
    lambda v: v["intakes"].append(dict(v["intakes"][0], id=None, chart_no="T-4A55", report_ref="", seq=3)),
    lambda v: v["state"]["receipts"][A].update(hold=["CORRECTION", 4]),
    lambda v: v["state"]["audited"].update(lab_check=1),
])
def test_insufficient_evidence_never_opens_a_work_copy(change):
    copy = copy_of()
    value = evidence_for(copy)
    change(value)
    found = judge(value, copy)
    with pytest.raises(RestoreStop, match="^RESTORE_EVIDENCE_INSUFFICIENT$"):
        decide(value, found, found)


def test_unattributed_audit_gap_in_the_copy_never_opens_a_work_copy():
    copy = copy_of()
    value = evidence_for(copy)
    copy["audited"]["lab_hold"] = 1
    found = judge(value, copy)
    with pytest.raises(RestoreStop, match="^RESTORE_EVIDENCE_INSUFFICIENT$"):
        decide(value, found, found)


@pytest.mark.parametrize("change", [
    lambda row: row.update(chart_no="4A01"), lambda row: row.update(kind="OTHER"), lambda row: row.pop("report_ref"),
    lambda row: row.update(report_ref=None), lambda row: row.update(report_ref=7), lambda row: row.update(exam_kinds="AB"),
    lambda row: row.update(exam_kinds=[None]), lambda row: row.update(seq=True), lambda row: row.update(date="2026-11-5"),
    lambda row: row.update(patient_name=None), lambda row: row.update(patient_name="테스트\n"),
    lambda row: row.update(patient_name="이름"), lambda row: row.update(note="합성"), lambda row: row.update(id="not-a-uuid"), lambda row: row.update(date="11-05"),
])
def test_unusable_evidence_stops_instead_of_being_skipped(change):
    copy = copy_of()
    value = evidence_for(copy)
    change(value["intakes"][0])
    with pytest.raises((RestoreStop, ValueError)):
        judge(value, copy)


@pytest.mark.parametrize("critical,history,reviewed,reported,expected", [
    ([], [], False, False, (False, "UNCONFIRMED")),
    (["AST"], [], True, False, (True, "CONFIRMED")),
    (["AST"], [("REPORT", ["AST"])], True, True, (False, "CONFIRMED")),
    (["AST", "GGT"], [("REPORT", ["AST"])], True, True, (True, "CONFIRMED")),
    (["AST"], [("REPORT", ["AST"]), ("REVIEW_STARTED", ["AST"])], False, False, (False, "STARTED")),
    (["AST"], [("CONFIRMED", ["AST"]), ("REVIEW_STARTED", ["AST"]), ("REVIEW_STARTED", ["AST"])], False, False, (True, "STARTED")),
])
def test_critical_and_interrupted_review_are_read_from_rows(critical, history, reviewed, reported, expected):
    items = [dict(name=name, critical=name in critical) for name in ("AST", "GGT")]
    events = [dict(action=action, items=names) for action, names in history]
    assert review_state(True, items, events, reviewed, reported) == expected


# ---------- 실제 PostgreSQL

def read(service):
    with transaction(service.engine) as db:
        return read_copy(db)


def test_rows_and_audit_chain_come_from_one_snapshot(logged):
    client, service = logged
    first, _ = guard.pair(client, service)
    before = read(service)
    with transaction(service.engine) as db, ThreadPoolExecutor(1) as pool:
        db.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        db.exec_driver_sql("SELECT 1 FROM lab_cases")
        # 읽는 도중 다른 연결이 보류와 감사를 저장한다.
        assert pool.submit(guard.hold, client, first).result().status_code == 303
        assert read_copy(db) == before
    after = read(service)
    assert after["sequence"] > before["sequence"] and after["receipts"][str(first)]["hold"]


def test_saved_rows_give_the_same_independent_states(logged):
    client, service = logged
    first, second = guard.pair(client, service, critical=True)
    before = read(service)
    assert {(row["unreported"], row["review"], row["hold"]) for row in before["receipts"].values()} == {(True, "CONFIRMED", None)}
    assert guard.hold(client, first).status_code == 303
    after = read(service)
    # 보류해도 위급 미보고는 남고, 같은 차트의 다른 회차는 그대로다.
    assert after["receipts"][str(first)] == dict(before["receipts"][str(first)], hold=["CORRECTION", 4], version=4)
    assert after["receipts"][str(second)] == before["receipts"][str(second)]
    assert after["links"] == [["EXACT", str(first)]] and after["sequence"] > before["sequence"] and after["chain_ok"]

    value = evidence_for(after)
    value["audit"]["last_hash"] = AccessLogger(service.engine).verify()["last"].hash
    found = judge(value, after)
    assert found["findings"] == [] and found["coverage"]["complete"]
    assert found["receipts"][str(first)]["pending"] == ["CRITICAL_UNREPORTED", "HOLD"]
    # 보류 전에 뜬 사본: 이번 사고의 회차와 감사 유실만 나온다. 줄어든 감사 행 수도 함께 센다.
    found = judge(value, before)
    assert codes(found) == {("HOLD_MISSING", str(first)), ("VERSION_BEHIND", str(first)), ("AUDIT_TAIL_MISSING", None)}
    assert found["audit"]["lost"] == after["sequence"] - before["sequence"]


def test_omitted_success_audit_is_counted_apart_from_the_external_anchor(logged):
    client, service = logged
    first, _ = guard.pair(client, service)
    with auth.insert_fault(service.engine, "access_logs", "RETURN NULL;", "WHEN (NEW.target_type='lab_check')"):
        assert guard.check(client, first, 3).status_code == 303
    copy = read(service)
    [row] = judge(evidence_for(copy), copy)["findings"][:1]
    assert row["code"] == "AUDIT_OMITTED" and row["id"] == "lab_check" and row["count"] == 1
    # 체인과 외부 순번은 맞는다. 그것만으로 업무 감사가 온전하다고 하지 않는다.
    assert judge(evidence_for(copy), copy)["audit"]["status"] == "MATCH"


@pytest.mark.parametrize("link", ["MISMATCH", "AUDIT_ONLY"])
def test_wrong_hold_audit_is_reported_on_its_receipt(logged, link):
    client, service = logged
    first, second = guard.pair(client, service)
    if link == "MISMATCH":
        assert guard.hold(client, first).status_code == 303
        # 앱은 어긋난 감사를 만들지 않는다. 보류 행만 바꾼 사본을 트랜잭션 안에서 읽는다.
        with service.engine.connect() as db, db.begin() as undo:
            db.exec_driver_sql("SET LOCAL session_replication_role = replica")
            db.exec_driver_sql("UPDATE lab_holds SET case_version = 9")
            copy = read_copy(db)
            undo.rollback()
        wanted = str(first)
    else:
        with service.engine.connect() as db, db.begin() as undo:
            db.exec_driver_sql("SET LOCAL session_replication_role = replica")
            wanted = str(db.execute(text("""UPDATE access_logs SET target_type='lab_hold', outcome=:outcome
                WHERE id = (SELECT id FROM access_logs WHERE target_type='lab_entry' ORDER BY sequence_no LIMIT 1)
                RETURNING id"""), {"outcome": f"OK:{second}:4"}).scalar_one())
            copy = read_copy(db)
            undo.rollback()
    rows = [row for row in judge(evidence_for(copy), copy)["findings"] if row["code"] == "AUDIT_LINK_MISMATCH"]
    assert [(row["id"], row["link"]) for row in rows] == [(wanted, link)]


def test_installed_gate_allows_only_confirmed_receipts(logged):
    client, service = logged
    first, second = guard.pair(client, service)
    exam = intake.intake(client, "STOOL", "T-9117")
    assert intake.send(client, intake.REGISTER, exam).status_code == 303
    with service.engine.connect() as db, db.begin() as undo:
        exam_id = db.scalar(text("SELECT id FROM exams"))
        named = dict(id=C, chart_no="T-L0101", patient_name="테스트혈액", date="2026-11-05", report_ref="", exam_kinds=["일반검진6종"])
        decision = dict(closable={str(first): False, str(second): True, str(exam_id): False, C: False}, supplement=[named], unconfirmed=0)
        with pytest.raises(RestoreStop, match="^GATE_COUNT_MISMATCH$"), db.begin_nested():
            install(db, dict(decision, closable={str(second): True, str(exam_id): False, C: False}))
        counts = install(db, decision)
        assert counts == dict(closable=1, blocked=3, supplement=1, unconfirmed=0) and gate_faults(db, counts) == []
        for sql, fault in (("ALTER TABLE exams DISABLE TRIGGER restore_gate", "GATE_TRIGGER"),
                           ("DROP TRIGGER restore_gate ON exam_results", "GATE_TRIGGER"),
                           ("CREATE OR REPLACE FUNCTION restore_gate.no_intake() RETURNS trigger LANGUAGE plpgsql AS "
                            "'BEGIN RETURN NEW; END'", "GATE_FUNCTION"),
                           ("UPDATE restore_gate.receipts SET closable = true", "GATE_LIST"),
                           ("ALTER ROLE CURRENT_USER SET session_replication_role = replica", "GATE_SETTING")):
            with db.begin_nested() as broken:
                db.exec_driver_sql(sql)
                assert gate_faults(db, counts) == [fault]
                broken.rollback()

        def stops(code, sql, **values):
            with pytest.raises(DBAPIError) as error, db.begin_nested():
                db.execute(text(sql), values)
            assert error.value.orig.diag.message_primary == code and error.value.orig.diag.message_detail is None

        close = "UPDATE lab_cases SET checked_at=now(), checked_by='direct' WHERE id=:id"
        copied = """INSERT INTO lab_cases SELECT (jsonb_populate_record(l, CAST(:new AS jsonb))).* FROM lab_cases l WHERE l.id=:id"""
        plain = dict(id=C, report_ref="", version=1)
        stops("RESTORE_CLOSE_BLOCKED", close, id=first)
        stops("RESTORE_CLOSE_BLOCKED", """INSERT INTO exam_results (id, exam_id, result_code, findings, sydney, review_codes,
            created_at, updated_at) VALUES (gen_random_uuid(), :id, 'X', '[]', '[]', '[]', now(), now())""", id=exam_id)
        for wrong in (dict(id=A), dict(received_date="2026-11-04"), dict(report_ref="TEST-LAB-X"), dict(exam_kinds=["기타"]),
                      dict(checked_at="2026-11-05T09:00:00+09:00")):
            stops("RESTORE_INTAKE_BLOCKED", copied, id=second, new=json.dumps({**plain, **wrong}))
        with db.begin_nested() as renamed:  # 이름만 다른 같은 차트
            db.execute(text("UPDATE patients SET name='테스트다른이' WHERE chart_no='T-L0101'"))
            stops("RESTORE_INTAKE_BLOCKED", copied, id=second, new=json.dumps(plain))
            renamed.rollback()
        assert db.execute(text(copied), dict(id=second, new=json.dumps(plain))).rowcount == 1
        stops("RESTORE_CLOSE_BLOCKED", close, id=C)
        assert db.execute(text(close), dict(id=second)).rowcount == 1
        undo.rollback()


def everything(db):
    return db.execute(text("""SELECT (SELECT array_agg(row(relname, relowner, relacl::text)::text ORDER BY oid) FROM pg_class
        WHERE relnamespace='public'::regnamespace), (SELECT array_agg(rolname::text ORDER BY oid) FROM pg_roles),
        (SELECT array_agg(version_num::text) FROM alembic_version)""")).one()


def test_unmarked_database_is_refused_before_anything_is_written(clean, monkeypatch):
    for project in ("", "nx-restore-000000000000", "coriops"):
        monkeypatch.setenv("SYNTHETIC_RESTORE_PROJECT", project)
        with clean.connect() as db:
            before = everything(db)
            for role in ("e", "w"):
                with pytest.raises(RestoreStop, match="^SYNTHETIC_RESTORE_REQUIRED$"):
                    require_target(db, role)
            assert everything(db) == before


@pytest.mark.parametrize("ddl,stop", [
    ("SELECT 1", None),
    ("INSERT INTO alembic_version VALUES ('0010_corrections')", "MULTIPLE_MIGRATION_VERSIONS"),
    ("DELETE FROM alembic_version", "MIGRATION_VERSION_MISSING"),
    ("DROP TABLE alembic_version", "UNSUPPORTED_LEDGER_SCHEMA"),
    ("UPDATE alembic_version SET version_num='0099_future'", "UNSUPPORTED_LEDGER_SCHEMA"),
    ("CREATE TABLE extra (id int)", "UNSUPPORTED_LEDGER_SCHEMA"),
    ("ALTER TABLE lab_cases DISABLE TRIGGER lab_cases_held_no_close", "LAB_HOLD_TRIGGER_DISABLED"),
    ("CREATE ROLE nexus_app NOLOGIN", "RESTORE_ROLES_PRESENT"),
    ("CREATE ROLE synthetic_login LOGIN", "RESTORE_ROLES_PRESENT"),
    ("INSERT INTO patients SELECT gen_random_uuid(), '4A01', '테스트혈액', now(), now()", "SYNTHETIC_DATA_REQUIRED"),
    ("INSERT INTO patients SELECT gen_random_uuid(), 'T-4A01', '이름', now(), now()", "SYNTHETIC_DATA_REQUIRED"),
])
def test_copy_is_checked_before_it_is_sealed_or_gated(clean, ddl, stop):
    with clean.connect() as db, db.begin() as undo:
        db.exec_driver_sql(ddl)
        if stop is None:
            assert check_copy(db) == "0011_lab_hold_guard"
            with pytest.raises(RestoreStop, match="^WORK_COPY_NOT_CLOSED$"):
                check_copy(db, closed=True)
        else:
            with pytest.raises(RestoreStop, match=f"^{stop}$"):
                check_copy(db)
        undo.rollback()


def test_prepare_names_a_sealed_copy_and_a_wrong_database_before_writing(clean):
    with clean.connect() as db, db.begin() as undo:
        before = everything(db)
        with pytest.raises(SchemaStop, match="^DEDICATED_DATABASE_REQUIRED$"):
            prepare(db)
        name = db.scalar(text("SELECT quote_ident(current_database())"))
        db.exec_driver_sql(f"ALTER DATABASE {name} SET default_transaction_read_only = on")
        # 세션에서 읽기 전용을 풀어도 봉인된 DB로 본다.
        db.exec_driver_sql("SET LOCAL default_transaction_read_only = off")
        assert check_copy(db, closed=True) == "0011_lab_hold_guard"
        for stop, call in ((SchemaStop, prepare), (RestoreStop, check_copy)):
            with pytest.raises(stop, match="^RESTORE_COPY_SEALED$"):
                call(db)
        assert everything(db) == before
        undo.rollback()


def test_default_read_only_alone_is_not_a_seal(clean):
    with clean.connect() as db, db.begin() as undo:
        db.exec_driver_sql("CREATE ROLE nexus_backup LOGIN; CREATE ROLE nexus_app LOGIN")
        name = db.scalar(text("SELECT quote_ident(current_database())"))
        db.exec_driver_sql(f"ALTER DATABASE {name} SET default_transaction_read_only = on")
        faults = seal_faults(db)
        assert {"CONNECTION_RULES_OPEN", "APP_ROLE_PRESENT", "UNEXPECTED_LOGIN_ROLE", "READER_CAN_WRITE"} <= set(faults)
        undo.rollback()
    # 마지막 두 줄이 나머지 접속을 계정과 무관하게 거부한다.
    assert access_rules("owner")[-2:] == ["local all all reject", "host all all all reject"]
    assert sum("nexus" in rule for rule in access_rules("owner")) == 1
