"""실제 제약 오류의 앱·Uvicorn 로그와 PostgreSQL 자체 로그를 구분해 대조한다. 값과 행은 출력하지 않는다."""

import json
import re

from close_rehearsal import isolated_stack
from privacy_rehearsal import server_errors


def database_log(text):
    """기본 접두어의 DB 로그를 ERROR·DETAIL·STATEMENT 등 줄 종류별로 모은다."""
    places, current = {}, None
    for line in text.splitlines():
        match = re.match(r"\d{4}-\d\d-\d\d \S+ \S+ \[\d+\] ([A-Z]+):  ", line)
        current = match[1] if match else current
        places[current] = places.get(current, "") + line + "\n"
    return places


def main():
    with isolated_stack(server=True) as compose:
        compose("up", "-d", "--no-deps", "--wait", "ledger")
        evidence = json.loads(compose("run", "--rm", "--no-deps", "-T", "prepare", "python",
                                      "-m", "scripts.constraint_probe", capture=True))
        app, pg = (compose("logs", "--no-color", "--no-log-prefix", name, capture=True) for name in ("ledger", "db"))
    seen = server_errors(app)
    for number, expected in evidence["errors"].items():
        assert seen.pop(number) == tuple(expected), "LOG_MISMATCH"
    # 처리된 409는 앱 로그를 만들지 않는다. 서버 자체 경고 외에 남는 줄이 없어야 한다.
    assert all(stage == "SERVER" for stage, _ in seen.values()), "UNEXPECTED_SERVER_LOG"
    places = database_log(pg)
    for name in ("uq_exams_report_ref", "uq_lab_report_ref", "staff_username_key", "probe_check"):
        assert name in places["ERROR"], "CONSTRAINT_NOT_REACHED"
    print("PG16 real constraints:", len(evidence["errors"]), "HTTP 500 matched; app log values: 0")
    for case in evidence["cases"]:
        for label, value in case["values"].items():
            assert value not in app, "VALUE_IN_APP_LOG"
            # 알려진 노출이다. 0건이라고 주장하지 않고, 예상한 줄에만 있는지 확인한다.
            assert value in places[case["place"]], "EXPOSURE_CHANGED"
            assert value not in places.get("STATEMENT", ""), "VALUE_IN_STATEMENT"
            assert case["place"] == "ERROR" or value not in places["ERROR"], "VALUE_IN_ERROR"
        print(f"- {case['name']} ({case['path']}): DB {case['place']}에 {'·'.join(case['values'])} 노출")


if __name__ == "__main__":
    main()
