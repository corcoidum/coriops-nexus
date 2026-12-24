# 3A · 할 일 처리 사유 비표시와 독립 재시험

2026-12-24, 합성 TECH 검증. [A42](open-questions.md)에 따라 본인도 다른 담당자도 목록에서 처리 사유를 읽을 수 없다. 기존 원문과 신규 입력, 해당 없음 사유 필수, 담당 역할·처리자·시각·감사·집계는 유지한다. 기존 엑셀을 계속 사용하고 기본 가져오기 저장 차단과 `HOLD_EXCEL`을 유지한다. 운영 승인, 원내망 시험, 실제 인쇄, 임상 판단은 범위 밖이다.

## 변경 경계와 복귀

- 출발점은 Draft #33 `082ea15e6e8e8b809197ad361bafe2c4f8cce663`이다. #19 `b26126cba0b2b50f6b3ae7eb168b74b263232e60`의 마지막 커밋에서 목록 전용 필드와 템플릿, A42 문구와 단위 검증만 반영했다. `snapshot()`의 각 행은 ID·규칙·제목·담당 역할·기한·상태·처리 시각·처리자만 가진 `TaskListItem`과 원회차 링크·처리 가능 여부를 제공한다. 원본 Task와 DB 조회는 여전히 사유를 포함하므로 목록 경계 밖에서 그대로 직렬화하지 않는다.
- 홈은 기존대로 `snapshot()`에서 건수만 사용하고 원회차는 기존 단건 `task_source`로 찾는다. 성능 변경, 스키마·DB 기본값, 운영 의존성, 권한표·접속 설정 변경은 없다. 별도 JSON 목록 엔드포인트와 할 일 페이지 번호는 없다. 내부 목록 API·렌더링 문맥·HTML 전체와 실제 장부 페이지 이동을 구분한다.
- 미병합 상태에서는 3A를 적용하지 않으면 #33 그대로다. #33은 사유를 노출하므로 문제가 생기면 목록 사용을 중지하고 엑셀을 유지한다. 반영 뒤 복귀가 필요하면 별도 검토 브랜치에서 시험 커밋 `f439c6f`과 구현 커밋 `08232cc`의 역변경을 순서대로 검토한다. A42 결정 기록은 보존하고 사유가 보이는 버전으로 업무를 재개하지 않는다. DB 복원·사유 삭제·출력 재시도는 필요하지 않다. 다시 적용한 뒤 아래 회귀와 읽기 대조를 통과해야 한다.

## 계보와 충돌 확인

GitHub PR 상태와 Git 객체를 함께 확인했다. 표의 SHA는 각 PR의 head이며 누적 수는 `git rev-list --count 800ba166..SHA`다. 같은 변경을 중복 합산하지 않는다.

| PR | head | 대상과 상태 | main에 없는 커밋 |
|---|---|---|---:|
| #19 | b26126cb | main 대상 별도 Draft, 원본 일괄 조회·검체 조건·A42 | 4 |
| #24 | d5d5eb9a | main에 병합, HTTPS | 0 |
| #25 | 432c9888 | #24 브랜치에 병합, DB 계정·감사 | 10 |
| #26 | 4c4065a1 | #25 대상 Draft, 기간 대조 | 13 |
| #27 | 9eaaacee | #26 대상 Draft, 복원·보충 | 24 |
| #28 | b186d7b5 | #27 브랜치에 병합, 출력 복구 | 23 |
| #29 | 970ec76f | #27 대상 Draft, 혈액 1A | 51 |
| #30 | a10464da | #29 대상 Draft, 접수·인계 1B | 62 |
| #31 | 99638c6c | #30 대상 Draft, 정정 2A | 83 |
| #32 | 53be0670 | #31 대상 Draft, 엑셀 2B | 114 |
| #33 | 082ea15e | #32 대상 Draft, 마감·재출력 2C | 145 |

- main `800ba1661bf7e5ca43aa470a2a1649673cf1b789`은 #24 head와 트리가 같다. #25 병합본 `69afe580`은 #24 브랜치에만 있고 #25 head와 트리가 같다. #28은 `09888aae`와 `b186d7b5`의 병합본 #27에 포함된다. #30은 `47cefcd`에서 #29 최신 head를 포함했다. #24~33 head는 전부 #33의 조상 또는 자신이다. main과 #33의 좌우 차이는 1/145, 공통 조상은 #24 head다. #25~33의 내용은 아직 main에 들어가지 않았다.
- `git merge-tree --write-tree --name-only f439c6f <비교 SHA>`에서 main·#24~33·#25 병합본은 모두 3A 코드 트리 `3782b9b1c83723cccd1ca754088f755834b13af3`와 동일했다. #19의 공통 조상은 `b5331ef7`이다. main과 #19만 비교하면 충돌이 없지만 #33과 #19는 아래 앞 다섯 파일에서 충돌하고 3A와 #19는 여섯 파일에서 충돌한다. 실제 merge·checkout은 하지 않았다.

| 충돌 위치 | 후속 통합 때 유지할 동작 |
|---|---|
| `app/home.py` | 정정 미결 건수와 역할별 할 일 건수를 각각 확인한다. |
| `app/main.py` | 기본 합성 이관 비활성화와 FormJournal을 보존한다. 원본 조회 함수와 생성자 인자를 함께 맞춘다. |
| `app/modules/endoscopy_pathology/ledger_db.py` | 검체 없는 원행까지 대조하는 import_entries, NOWAIT 잠금과 별개로 목록 원본의 검체 조건을 확인한다. |
| `app/modules/endoscopy_pathology/manual_dashboard.py` | 커밋 이후 처리·출력 경로·폼 검증을 유지한다. 같은 차트의 다른 회차로 대신 연결하지 않는다. |
| `tests/prototype/test_auth_access_log.py` | 기존 경합 시험의 time 등 import와 접속기록·롤백 시험을 모두 유지한다. |
| `app/task_dashboard.py` | 단건·일괄 호출 규약이 다르다. 원본 Task는 내부 조회에만 쓰고 행에는 허용 필드만 넣는다. |

후속 #19 통합에서는 자동 병합되는 템플릿·A42·단위 시험도 검토한다. 홈 원본 조회 0회, 비어 있지 않은 목록의 원본 조회 1회 등은 #19의 별도 목표다. 3A에서는 측정하거나 도입하지 않았다. 검체 누락 시 #19의 과거 상세 404 가정을 그대로 가져오지 않는다.

## 독립 재시험 순서

깨끗한 전용 작업공간과 로컬 Docker, Python 3.12 및 프로젝트 고정 의존성을 사용한다. 실자료·기존 DB·기존 출력 폴더·시연 서비스는 연결하지 않는다. 아래 기본 시험은 일회용 프로젝트·이미지와 내부망 PG16 tmpfs만 사용한다.

```sh
git rev-parse HEAD HEAD^{tree}
git diff --check 082ea15e..HEAD
git diff --stat 082ea15e..HEAD
git merge-tree --write-tree --name-only HEAD 800ba166
git merge-tree --write-tree --name-only HEAD b26126cb  # 예상 종료 코드 1, 위 6개 충돌
```

```sh
(
  set -eu
  project="nx3a-$(python -c 'import secrets; print(secrets.token_hex(6))')"
  export CORIOPS_TEST_DB_PASSWORD="$(python -c 'import secrets; print(secrets.token_hex(24))')"
  compose_3a() {
    printf 'services:\n  test:\n    image: %s:test\n' "$project" |
      docker compose --env-file /dev/null -p "$project" -f docker-compose.prototype.yml -f - --profile test "$@"
  }
  trap 'compose_3a down --timeout 5' EXIT
  compose_3a run --build --rm -T test sh -ec '
    python -m pyflakes app tests migrations scripts
    python scripts/gen_docs.py --check
    python -m pytest --collect-only -q
    PYTHONPATH=/workspace/tests/prototype python -m pytest --collect-only -q tests/ledger
    python -m pytest -q'
)
python scripts/close_rehearsal.py task_privacy
python scripts/close_rehearsal.py
python scripts/https_smoke.py
python scripts/verify_backup.py
```

CI의 `python scripts/ledger_smoke.py`는 전용 임시 폴더와 빈 루프백 8766이 필요하며 마지막에 전체 `close_rehearsal.py`도 호출한다. 로컬에서는 `python -c 'from scripts.ledger_smoke import main; main()'`과 위 별도 회귀를 나누어 실행했다. Windows 작업의 명령은 `python -m pytest -q tests/pdf_worker tests/host`다.

### 사전 기대 원장과 판정

1. `tests/ledger/test_task_privacy.py`는 2026-11-05 10시 KST 기준 같은 차트·같은 날 정상 6회와 검체가 처음부터 없는 1회를 만든다. 합성 Candidate로 기한과 역할을 지정한다. 닫힌 4건은 기존 간호 완료·신규 간호 완료·신규 원무 해당 없음·검체 누락 자동 해소다. 열린 3건은 간호 기한 지남, 원장 오늘, 원무 이후 대기다. 시각·표식·역할·회차를 응답보다 먼저 확정한다.
2. 전용 PG16에서 `check_runtime()`을 통과한 비소유 nexus_app과 별도 nexus_backup READ ONLY를 쓴다. 네 역할의 비어 있지 않은 조합 15개로 홈 15회, mine/all × open/overdue/today/pending/done 목록 150회를 조회한다. 책임자 단독은 홈 카드 없음·목록 403 10회, 나머지 140회는 기대 ID·건수·처리 가능 여부·빈 화면이 일치해야 한다. HTML 전체 바이트, 엔티티·URL 디코딩한 속성 포함 본문과 헤더, 템플릿 문맥, 행 직렬화와 필드에서 표식과 사유 필드가 없어야 한다.
3. 담당 외 403, 사유 공란 422, 재전송 409, 잘못된 필터 422와 성공 303의 복귀 주소를 확인한다. 정상 원본 6개는 조직·CLO·분변별 정확한 selected_id로 연다. 누락 건은 자동 해소 전후 모두 목록 링크가 없고 직접 상세는 해당 회차 200·검체 근거 누락·읽기 전용이어야 한다. 자동 해소가 검체 복구를 의미하지 않는다.
4. 별도 SQL로 tasks 7개 전체의 ID·subject_id·담당·상태·처리자·원문·시각, specimens 6개와 누락 회차 0개, access_logs의 처리 거부 1·성공 2, 목록 성공 143건의 담당자·건수·순서, 감사 원문 표식 부재와 사슬을 확인한다. 기존 1건은 저장 계층으로 사전 구성해 신규 HTTP 성공 수에 넣지 않는다. 기존 권한·감사 실패 원자성은 `test_task_close_is_audited_atomic_and_role_checked`로 재검사한다.
5. 브라우저 재시험은 새 격리 PG16·기본 장부 서버의 임시 루프백 포트와 빈 Chrome 프로필 두 개를 사용한다. 당일 수령 전 조직 49회와 7일 전 인계 대기 2회를 먼저 등록한다. 간호 계정으로 홈에서 목록에 들어가 각 행의 원회차 UUID를 기록하고 서로 다른 합성 표식으로 완료·해당 없음을 제출한다. 빈 목록 → 전체 → 처리됨 → 원본 → 장부 다음·이전으로 이동한다. 원무 계정에서도 같은 조회를 한다. 허용 대역 밖이면 설정 변경 없이 중지한다. 응답과 DOM에 표식이 없고 두 회차만 원문과 처리자를 유지해야 한다.

## 3A 실측과 한계

- 코드·시험 기준 `f439c6f795a14a5c3917f41a5c32f249c1c99fc3`. 기본 시험과 HTTPS·복원은 앱·기본 시험 수정 후 별도 ledger 시험을 추가하는 동안 실행했다. 최종 코드의 정적 검사와 두 묶음 수집을 다시 확인했다. Linux Docker Python 3.12, PG 16.14에서 기본 1,429개 수집·통과(프로토타입 1,408, PDF 6, 호스트 15), 별도 53개 수집·통과(게시 경합 30, 마감 8, 제외 원행 6, 검사명 미상 8, A42 1). 두 실행 모두 경고 2개로 OpenTelemetry·Starlette 의존성 폐기 예고다.
- `pyproject.toml` 기본 testpaths는 tests/ledger를 포함하지 않는다. 두 수집 결과에서 node ID 1,482개가 고유하고, `tests/**/test_*.py` 41개에서 AST로 찾은 test_ 함수 557개가 모두 수집됐다. `db_safety.py`의 test_database_environment는 시험 시작 전 환경 검사 함수다. CI는 별도 수집 결과를 스크립트 내부에서만 세므로 요약 로그로 각 실행 ID의 일대일 대응이나 설계되지 않은 경우까지 보증할 수 없다.
- Chrome 두 계정의 문서 응답 22건과 이동 후 DOM을 확인했다. 51회차 장부 행은 50→1→50이었다. 별도 읽기 SQL에서 각 UUID에 해당하는 원문·처리자와 처리 성공 2건, 목록 8건, 감사 사슬 정상 확인. 장부 스모크의 외부 기준 MATCH→APPENDED, 격리 HTTPS 허용·거부, 암호화 복원 및 외부 기준 MATCH, 게시 파일 부재 보류와 별도 사본 검증, HOLD_EXCEL을 확인했다.
- [#33 기존 CI](https://github.com/corcoidum/coriops-nexus/actions/runs/51487230303)는 시험 병합본 `7670042cddc9775447d1aec50062f3ae713c5c49`에서 기본 1,429개·별도 52개·Windows 21개 통과다. 새 Draft의 증거는 해당 run에서 checkout SHA, 부모 순서(base, head), 트리와 두 job의 로그를 별도로 대조한다. 기존 CI를 3A의 Windows·원격 통과 근거로 쓰지 않는다. 현장 PC·원내 HTTPS·실제 엑셀·물리 출력·운영 감사 보관 및 법적 적합성은 미확인이다.
