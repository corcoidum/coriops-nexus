"""4B 사전 기대 원장. DB를 만들기 전에 정한 값이며 응답이나 조회 결과에서 만들지 않는다. 외부 패키지를 쓰지 않는다."""

# 단계마다 앞 앱에서 만든 업무와, 중지 중에 제출해 거부된 뒤 새 앱에서 직원이 다시 낸 업무를 구분한다.
# (앱, DB 버전)
STAGES = (("pr29", "0008_lab_holds"), ("pr30", "0009_form_events"), ("pr31", "0010_corrections"),
          ("pr35", "0010_corrections"), ("now", "0011_lab_hold_guard"))
LAST = len(STAGES) - 1

# 같은 0010을 쓰는 두 서버. 빌드 입력을 바꿔도 기대 커밋과 정상 접수는 따라 바뀌지 않는다.
OLD_COMMIT = "99638c6c9631062d8a38317752e068c58a995859"
NEW_COMMIT = "e5b93726519b5537af68cb2392d9133b3a16318c"
GUARD_ENTRY = ("T-4BG1", "2026-11-05", "BIOPSY", "stomach", 2, "cutoveradmin", "CREATE", "ledger_entry", "OK")


# #35부터는 이전 출력에 준비 근거가 없으면 같은 장부의 새 출력을 보류한다. #30·#31이 만든 출력 두 건에는 그 근거가 없다.
# 이관이 이 차단을 풀거나 근거를 만들어 내면 안 된다.
BLOCKED_EXPORTS = 2


def chart(stage, tail):
    return f"T-4B{stage}{tail}"


def has_corrections(stage):
    return STAGES[stage][1] >= "0010"


def stage_receipts(stage, *, resumed):
    """접수번호 끝자리 -> (종결, 보류 사유, 정정 요청 수). resumed는 다음 앱에서 다시 낸 뒤의 값이다."""
    rows = {"H": (False, "CORRECTION", 0), "C": (True, None, 0), "P": (resumed, None, 0)}
    if has_corrections(stage):
        rows |= {"R": (False, None, 1), "Q": (False, None, int(resumed))}
    if resumed:
        rows["L"] = (False, None, 0)
    return rows


def ledger(stage, *, resumed=False):
    """stage의 앱까지 업무를 넣은 시점의 전체 원장. resumed면 그 단계에서 막혔던 제출을 다음 앱이 저장한 뒤다."""
    receipts, exams = {}, {}
    for number in range(stage + 1):
        done = number < stage or resumed
        for tail, row in stage_receipts(number, resumed=done).items():
            receipts[chart(number, tail)] = row
        exams[chart(number, "B")] = done  # 인계 여부
        if done:
            exams[chart(number, "X")] = number < stage - 1 or number < stage and resumed
    finished = stage + resumed
    holds = {}
    for number in range(stage + 1):  # 3C 전의 앱은 보류 감사에 회차를 적지 않았다.
        kind = "EXACT" if STAGES[number][1] >= "0011" else "HOLD_ONLY"
        holds[kind] = holds.get(kind, 0) + 1
    if "HOLD_ONLY" in holds:
        holds["UNLINKED"] = holds["HOLD_ONLY"]
    return dict(receipts=receipts, exams=exams, handoffs=finished, exports=min(finished, BLOCKED_EXPORTS), holds=holds)


def fresh():
    """새 DB에 현재 앱으로 첫 업무를 넣은 원장. 옛 세대의 보류 감사는 없다."""
    return dict(ledger(0), holds={"EXACT": 1})


def pending(stage):
    """중지 중에 떠 있던 구앱으로 보내는 제출."""
    return ["handoff", "register", "lab_intake", "check", "export", *(["correct", "check_corrected"] if has_corrections(stage) else [])]


# 여는 버전의 앱에서 옛 폼을 다시 냈을 때. 0008의 폼에는 요청 번호가 없어 새 화면에서 다시 받아야 한다.
STALE = {0: {"handoff": 422, "register": 422, "lab_intake": 422}}
