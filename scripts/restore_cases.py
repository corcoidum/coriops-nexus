"""4A 리허설의 사전 원장과 기대 판정. DB를 만들기 전에 정한 값이며 조회 결과로 고치지 않는다.

리허설은 시작과 끝에 이 파일의 해시를 비교한다. 이름·결과값은 없고 차트번호는 합성이다.
"""

# 회차 -> (차트번호, 복원점의 상태, 복원점 이후의 상태)
# 상태는 (버전, 종결, 보류 사유, 위급 미보고, 검토, 정정 단계). 복원점 이후 상태의 None은 변화 없음이다.
RECEIPTS = {
    "P1": ("T-4A01", (3, False, None, False, "CONFIRMED", 0), None),  # 미결 없는 정상 대조군
    "P2": ("T-4A01", (4, False, "CORRECTION", False, "CONFIRMED", 0), None),  # 같은 차트의 보류 단독
    "P3": ("T-4A02", (4, True, None, False, "CONFIRMED", 0), None),
    "P4": ("T-4A03", (4, False, "CORRECTION", True, "CONFIRMED", 0), None),  # 보류 + 위급 미보고
    "P5": ("T-4A04", (5, False, None, False, "STARTED", 0), None),  # 보고 뒤 재검토 중단
    "P6": ("T-4A05", (5, False, "REVIEW_UNKNOWN", False, "CONFIRMED", 1), None),  # 보류 + 정정
    "P7": ("T-4A06", (6, False, "CORRECTION", True, "STARTED", 1), None),  # 네 가지 공존
    "P8": ("T-4A07", (4, False, None, False, "CONFIRMED", 1), None),
    "P9": ("T-4A08", (1, False, None, False, "NO_RESULT", 0), None),  # 같은 날 정상 반복 검사
    "PA": ("T-4A08", (1, False, None, False, "NO_RESULT", 0), None),
    "R6": ("T-4A09", (3, False, None, False, "CONFIRMED", 0), (4, False, "CORRECTION", False, "CONFIRMED", 0)),
    "R7": ("T-4A09", (3, False, None, False, "CONFIRMED", 0), None),  # R6과 같은 차트의 다른 회차
    "C1": ("T-4A10", (3, False, None, False, "CONFIRMED", 0), (4, True, None, False, "CONFIRMED", 0)),
    "K1": ("T-4A11", (3, False, None, True, "CONFIRMED", 0), (4, False, None, False, "CONFIRMED", 0)),
    "V1": ("T-4A12", (3, False, None, False, "CONFIRMED", 0), (4, False, None, False, "CONFIRMED", 1)),
    # 복원점 이후 접수. N1의 원의뢰는 복원점 전에 있었고 N2는 원의뢰까지 유실된다. 둘은 같은 차트다.
    "N1": ("T-4A13", None, (3, False, None, False, "CONFIRMED", 0)),
    "N2": ("T-4A13", None, (4, False, "CORRECTION", False, "CONFIRMED", 0)),
}
EXAMS = {"E1": ("BIOPSY", "T-4A21"), "E2": ("CLO", "T-4A22"), "E3": ("STOOL", "T-4A23")}
PENDING = {
    "P1": [], "P2": ["HOLD"], "P3": [], "P4": ["CRITICAL_UNREPORTED", "HOLD"], "P5": ["REVIEW_INTERRUPTED"],
    "P6": ["CORRECTION", "HOLD"], "P7": ["CORRECTION", "CRITICAL_UNREPORTED", "HOLD", "REVIEW_INTERRUPTED"],
    "P8": ["CORRECTION"], "P9": [], "PA": [], "R6": [], "R7": [], "C1": [], "K1": ["CRITICAL_UNREPORTED"], "V1": [],
    "E1": [], "E2": [], "E3": [],
}
# 양쪽 중 한쪽이라도 미결이면 미결이다. 외부에서 보고가 끝난 K1도 사본에서는 아직 미보고다.
PENDING_LATER = {**PENDING, "R6": ["HOLD"], "V1": ["CORRECTION"], "N1": [], "N2": ["HOLD"]}
# 0010의 보류 감사에는 회차가 없다. 건수만 맞고 어느 회차인지는 잇지 않는다.
LINKS = {"HOLD_ONLY": 4, "UNLINKED": 4}

# 0005(main)의 별도 원장. 앱은 보류를 적지 못하므로 L2·L3의 보류는 수기 중지대장에만 있다. L5~L7은 복원점 뒤의 접수다.
# main은 번호를 결과 입력 때 저장하므로 셋 다 번호가 비어 있다. L6은 원의뢰·이름도 없고, L7은 원의뢰만 없다.
LEGACY = {"L1": "T-4B01", "L2": "T-4B02", "L3": "T-4B02", "L4": "T-4B02", "L5": "T-4B05", "L6": "T-4B06", "L7": "T-4B07"}
LEGACY_LOST, LEGACY_HELD, LEGACY_NO_ORDER = ("L5", "L6", "L7"), ("L2", "L3"), ("L6", "L7")
# 관문에 저장돼야 하는 건수. 0010은 PENDING_LATER와 LATER에서 미결·차이가 없는 여덟 회차만 종결할 수 있다.
GATE_COUNTS = dict(limits=["AUDIT_TAIL_UNEXPLAINED"], closable=8, blocked=12, supplement=2, unconfirmed=0)
LEGACY_LIMITS = ["AUDIT_TAIL_UNEXPLAINED", "NOT_RECORDED_IN_VERSION", "STOP_LEDGER_UNCORROBORATED"]
LEGACY_COUNTS = dict(limits=LEGACY_LIMITS, closable=2, blocked=5, supplement=2, unconfirmed=1)

S, I, O, L, A = "STATE_BASELINE", "INTAKE", "ORDER", "STOP_LEDGER", "AUDIT_ANCHOR"
# 시점별 기대 판정: 0 복원점, 1 R6만 보류한 뒤, 2 나머지 변화까지. 감사의 유실 행 수는 원본에서 따로 센다.
TAIL = ("AUDIT_TAIL_MISSING", None, (A,))
R6 = {("HOLD_MISSING", "R6", (S, L)), ("VERSION_BEHIND", "R6", (S,)), TAIL}
LATER = R6 | {
    ("VERSION_BEHIND", "C1", (S,)), ("CLOSE_MISSING", "C1", (S,)),
    ("VERSION_BEHIND", "K1", (S,)), ("CRITICAL_BEHIND", "K1", (S,)),
    ("VERSION_BEHIND", "V1", (S,)), ("CORRECTION_BEHIND", "V1", (S,)),
    ("MISSING_IN_COPY", "N1", (I, S)), ("MISSING_IN_COPY", "N2", (I, O, S)), ("HOLD_MISSING", "N2", (S, L)),
    ("UNSUPPORTED_CHANGED", "tasks", (S,)),
    ("ACCOUNT_REVERTED", "leaver", (S,)), ("ACCOUNT_REVERTED", "mover", (S,)), ("ACCOUNT_REVERTED", "logout", (S,)),
}
PHASES = (set(), R6, LATER)
LEGACY_FINDINGS = {("HOLD_NOT_RECORDED", "L2", (L,)), ("HOLD_NOT_RECORDED", "L3", (L,)), ("MISSING_IN_COPY", "L5", (I, S)),
                   ("MISSING_IN_COPY", "L6", (I, S)), ("MISSING_IN_COPY", "L7", (I, S)), TAIL}
# 유실된 감사 행의 내용을 직접 증명하는 근거는 없다. 다른 차이를 모두 찾아도 구간을 덮은 것이 아니다.
PHASE_GAPS = ([], ["AUDIT_TAIL_UNEXPLAINED"], ["AUDIT_TAIL_UNEXPLAINED"])
ACCOUNT_FIELDS = {"leaver": ["active", "changes", "sessions"], "mover": ["changes", "roles", "sessions"],
                  "logout": ["sessions"]}

# (이름, 바탕 시점, 더해지는 판정, 빠지는 판정, 구간을 덮지 못한 이유). 근거만 바꾸고 E는 그대로 둔다.
VARIANTS = (
    # 보류 근거의 유실: 어느 자료에서 빠졌는지에 따라 다르게 멈춘다.
    ("stop-line-lost", 1, {("HOLD_MISSING", "R6", (S,)), ("SOURCE_CONFLICT", "R6", (S, L))},
     {("HOLD_MISSING", "R6", (S, L))}, ["AUDIT_TAIL_UNEXPLAINED", "REGISTER_SEQUENCE_GAP", "SOURCE_CONFLICT"]),
    ("hold-hidden-in-both", 1, {("SOURCE_CONFLICT", "lab_hold", (S,))}, {("HOLD_MISSING", "R6", (S, L))},
     ["AUDIT_TAIL_UNEXPLAINED", "SOURCE_CONFLICT"]),
    ("hold-erased-but-audit-longer", 1, set(), R6 - {TAIL}, ["AUDIT_TAIL_UNEXPLAINED"]),
    ("hold-erased-with-other-account", 1, {("ACCOUNT_REVERTED", "mover", (S,))}, R6 - {TAIL}, ["AUDIT_TAIL_UNEXPLAINED"]),
    ("hold-erased-with-other-order", 1, {("MISSING_IN_COPY", "X1", (O,))}, R6 - {TAIL}, ["AUDIT_TAIL_UNEXPLAINED"]),
    ("stop-ledger-only", 1, {("HOLD_MISSING", "R6", (L,))}, R6, ["AUDIT_BASELINE_MISSING", "STATE_BASELINE_MISSING"]),
    ("stop-ledger-only-later", 2, {("HOLD_MISSING", "R6", (L,)), ("HOLD_MISSING", "N2", (L,)),
                                   ("MISSING_IN_COPY", "N1", (I,)), ("MISSING_IN_COPY", "N2", (I, O))},
     LATER, ["AUDIT_BASELINE_MISSING", "STATE_BASELINE_MISSING"]),
    ("outage-before-restore", 0, set(), set(), ["WINDOW_INVALID"]),
    ("all-older-than-outage", 0, set(), set(), ["AUDIT_BASELINE_NOT_AT_OUTAGE", "STATE_BASELINE_NOT_AT_OUTAGE"]),
    ("register-opened-late", 0, set(), set(), ["REGISTER_PERIOD_GAP"]),
    ("no-register", 0, set(), set(), ["REGISTER_MISSING"]),
    ("no-orders", 0, set(), set(), ["ORDERS_MISSING"]),
    # 분류마다 한 건씩
    ("paper-only-after-outage", 0, {("MISSING_IN_COPY", "X1", (I,))}, set(), []),
    ("intake-removed", 0, {("ONLY_IN_COPY", "P3", (I,)), ("SOURCE_CONFLICT", "P3", (I, S))}, set(), ["SOURCE_CONFLICT"]),
    ("only-in-copy", 0, {("ONLY_IN_COPY", "P3", (I, O, S))}, set(), []),
    ("duplicate-intake", 0, {("DUPLICATE_KEY", "P1", (I,))}, set(), []),
    ("intake-without-uuid", 0, {("AMBIGUOUS_MATCH", "INTAKE#P9", (I,))}, set(), []),
    ("intake-field", 0, {("FIELD_MISMATCH", "P1", (I,)), ("SOURCE_CONFLICT", "P1", (I, O))}, set(), ["SOURCE_CONFLICT"]),
    ("uuid-other-chart", 0, {("UUID_OTHER_TARGET", "P1", (I, O))}, set(), []),
    ("version-ahead", 0, {("VERSION_AHEAD", "P1", (S,))}, set(), []),
    ("hold-extra", 0, {("HOLD_EXTRA", "P2", (S, L)), ("SOURCE_CONFLICT", "lab_hold", (S,))}, set(), ["SOURCE_CONFLICT"]),
    ("hold-reason", 0, {("HOLD_MISMATCH", "P2", (S, L))}, set(), []),
    ("critical-conflict", 0, {("CRITICAL_CONFLICT", "P3", (S,))}, set(), []),
    ("critical-behind-held", 0, {("CRITICAL_BEHIND", "P4", (S,))}, set(), []),
    ("review-differs", 0, {("REVIEW_MISMATCH", "P5", (S,))}, set(), []),
    ("correction-behind-held", 0, {("CORRECTION_BEHIND", "P6", (S,))}, set(), []),
    # 감사 기준
    ("anchor-older", 0, {("AUDIT_APPENDED", None, (A,))}, set(), ["BASELINE_SEQUENCE_MISMATCH"]),
    ("anchor-tampered", 0, {("AUDIT_MISMATCH", None, (A,))}, set(), []),
    ("anchor-missing", 0, set(), set(), ["AUDIT_BASELINE_MISSING"]),
)
