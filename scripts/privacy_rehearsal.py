"""격리 PG16과 기본 장부 서버의 실제 응답·표준 출력·DB 로그를 각각 대조한다.

장애는 고정 문구 트리거·생략·단절뿐이다. 실제 제약 오류의 DB DETAIL은 constraint_rehearsal이 따로 확인한다.
"""

import json
import re

from close_rehearsal import isolated_stack


def server_errors(app):
    """예외 본문·스택·DB 상세·SQL·요청을 포함한 한 줄이라도 있으면 실패한다."""
    seen = {}
    for line in app.splitlines():
        match = re.fullmatch(r"[0-9T:+.\-]+ ([A-Z_]+) [A-Za-z]+ ([A-Z0-9]{5}|-) ([0-9a-f]{24})", line)
        assert match, "UNSAFE_SERVER_LOG"
        stage, state, number = match.groups()
        assert number not in seen
        seen[number] = stage, state
    return seen


def main():
    with isolated_stack(server=True) as compose:
        compose("up", "-d", "--no-deps", "--wait", "ledger")
        evidence = json.loads(compose("run", "--rm", "--no-deps", "-T", "prepare", "python",
                                      "-m", "scripts.privacy_probe", capture=True))
        app, pg = (compose("logs", "--no-color", "--no-log-prefix", name, capture=True)
                   for name in ("ledger", "db"))
        seen = server_errors(app)
        for number, expected in evidence["errors"].items():
            assert seen.pop(number) == tuple(expected), expected
        # 응답이 정상인 일반 규칙 실패 한 건 외에는 서버 자체 경고만 남을 수 있다.
        assert [v for v in seen.values() if v[0] != "SERVER"] == [("RULE", "P0001")]
        assert not any(word in pg for word in evidence["markers"]), "VALUE_IN_PG_LOG"
        assert not re.search(r"[a-f0-9]{8}-[a-f0-9-]{27}", pg)
        assert "PROBE_DETAIL" in pg and "INSERT INTO access_logs" in pg and "UPDATE tasks" in pg
        assert "STATEMENT:  COMMIT" in pg
        print("PG16 HTTP", len(evidence["errors"]), "injected failures matched. PG statements:",
              pg.count("STATEMENT:"), "synthetic identifiers: 0")


if __name__ == "__main__":
    main()
