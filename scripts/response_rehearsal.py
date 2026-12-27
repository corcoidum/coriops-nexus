"""격리 PG16과 실제 장부 서버에서 큰 응답이 끝까지 도착하는지, 발신 차단이 그대로인지 확인한다.

`--before <커밋>`을 주면 그 버전의 서버도 같은 DB에 띄워 비교한다. DB 구조가 현재와 같은 커밋이어야 한다.
호스트 포트·기존 컨테이너·볼륨은 쓰지 않는다. 결과에는 길이와 건수만 출력한다.
"""

import argparse
import json

from close_rehearsal import isolated_stack
from privacy_rehearsal import server_errors


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--before", metavar="COMMIT")
    before = parser.parse_args().before
    names = ["ledger", *(["before"] if before else [])]
    with isolated_stack(server=True, before=before) as compose:
        compose("run", "--rm", "--no-deps", "-T", "ledger", "python", "-m", "scripts.response_probe", "guard")
        print("실제 서버 설정의 발신 차단: DB 연결만 허용, 나머지 거부")
        compose("up", "-d", "--no-deps", "--wait", *names)
        evidence = json.loads(compose("run", "--rm", "--no-deps", "-T", "prepare", "python",
                                      "-m", "scripts.response_probe", *names, capture=True))
        for line in evidence["lines"]:
            print(line)
        app, pg = (compose("logs", "--no-color", "--no-log-prefix", name, capture=True) for name in ("ledger", "db"))
        # 느린 읽기와 중간에 끊은 요청까지 마친 뒤에도 서버 오류가 없어야 한다. 숨기지 않고 전체 줄을 검사한다.
        assert server_errors(app) == {}, "UNEXPECTED_SERVER_LOG"
        assert "ERROR:" not in pg, "UNEXPECTED_DATABASE_ERROR"
        if before:
            print("수정 전 서버의 오류 기록:", len(server_errors(
                compose("logs", "--no-color", "--no-log-prefix", "before", capture=True))), "건")
    print("큰 응답 리허설 통과")


if __name__ == "__main__":
    main()
