# 엑셀 미리보기와 가져오기 2B

기준은 Draft #31 `corcoidum/nexus-corrections-2a`의 `99638c6c9631062d8a38317752e068c58a995859`이다. [1A](lab-safety-1a.md)·[1B](intake-handoff-1b.md)·[2A](corrections-2a.md)와 양끝을 포함하는 [기간 대조](ledger-app.md#수기-장부-병행-검증-stage-p-3단계)를 유지한다. **기존 엑셀과 HOLD_EXCEL 유지. 실자료·운영 전환 금지.** Q25~27, 정정의 승인·해제와 의료 판단은 미결이다.

## 화면과 교대

| 목적 | 직원이 확인할 일 | 서버 경계 |
|---|---|---|
| 기간 대조 | 원접수로 정한 검사일 범위와 조직검체 또는 CLO 파일을 대조한다. 이전 미결도 별도 확인한다. | `POST /ledger/reconcile`은 원래 기간 비교와 원장부 링크를 유지한다. |
| 파일 미리보기 | 자동 시트 선택 또는 단일 장부로 읽는다. 신규 후보와 차이·오류를 살핀다. 전체 날짜 누락은 기간 대조에서 확인한다. | `POST /ledger/preview`는 저장용 폼을 발급하지 않는다. 두 읽기 전용 경로 모두 조회 감사만 남긴다. |
| 저장용 가져오기 | 격리 합성 시험에서만 별도 파일 선택 → 신규 건수·제외·차이 확인 → 직접 확정한다. ‘발급 당시 미리보기 다시 보기’는 이전 분류를 표시한다. | 기본 서버·로그인 없는 시연은 발급·조회·확정을 모두 거부한다. 개인 로그인과 감사 DB가 있는 시험 앱만 조립 시 `synthetic_imports=True`를 지정한다. HTTP·환경변수로 켤 수 없다. |

- 공용 PC 교대 시 기존 탭을 모두 닫고 로그아웃한다. 다음 직원은 본인 계정으로 로그인해 **원접수부터 다시 대조**한다. 이전 화면이 이미 표시한 내용은 서버가 원격으로 지울 수 없다. URL 복사·이전 탭·다른 로그인으로 넘기지 않는다.
- 오류·응답 유실·재시작이면 **자동 재전송 금지**. 기존 엑셀을 보존하고 원접수의 장부·검사일·회차와 시트 순번·행, 시도 계정·시간·건수, 중지 시각, 담당자와 다음 조치를 원내 수기 인수 기록에 남긴다. 다음 직원은 원본과 대조한 뒤 미확인 항목과 다음 조치를 되읽는다.
- 권한자가 원장부의 동일 회차·이관 묶음·인계 증빙을 재조회한다. 개인정보 책임자가 별도로 성공 감사의 직원·환자 UUID·건수와 대조한다. 같은 직원·시각·건수만으로 묶음을 특정하지 않는다. 이관 묶음 ID는 이번 감사의 직접 외래키가 아니다. 저장 확인 건은 재등록하지 않는다. 미저장이 확인된 경우에만 유효한 본인 폼을 직접 재시도하거나 새로 대조한다. 불일치·미확인이 남으면 중지를 유지한다.

## 기술 범위

- 저장용 `/ledger/import/preview`, `/review`, `/commit`은 POST만 쓴다. 각 요청의 CSRF, `ledger.view`, `excel.import`를 확인하고 처리 중 대기가 끝난 후 세션·활성 계정·권한을 재확인한다. 발급 직원 UUID와 세션마다 달라지는 CSRF의 결합 해시로 소유자를 구분한다. 미리보기 키는 난수의 해시로 메모리에만 둔다. 원문은 숨은 폼 값으로만 전달하고 URL·리다이렉트·오류·감사에 넣지 않는다. 기본 기동의 Uvicorn 접근 로그 비활성화와 no-store를 유지한다. 요청 본문을 별도 기록하지 않는다.
- 만료는 발급 후 15분이며 다시 봐도 연장하지 않는다. 앱당 최대 16개이며 재기동·다른 인스턴스에서는 다시 발급해야 한다. 만료 항목은 후속 발급 시 정리한다. 새 발급의 파싱·감사 커밋·렌더링이 실패해도 기존 폼을 교체하지 않는다. 발급·예약·해제 외에는 미리보기 잠금을 잡지 않는다.
- 저장할 때 모든 시트의 같은 장부·번호를 함께 확인한다. 번호가 비면 같은 장부·차트·검사일에서 양쪽의 알려진 검사종류를 대조한다. 번호가 둘 다 다르거나 서로 다른 검사종류로 구분되는 별도 회차를 일괄 금지하지 않는다. 파일 내 중복은 첫 행도 보류한다. 번호 유무 혼재로 구분 불가, 이름 충돌, 하나의 원접수에 여러 후보 또는 여러 원접수에 하나의 후보, 정정 미결과 일치, 형식 오류는 신규가 섞여도 배치 전체를 보류한다. 단일 무번호 원접수와 유일한 번호 행은 차이로만 표시하고 번호를 채우지 않는다. 제외된 요약 시트·결과 검토·미확인 열은 별도 원본 확인 대상이다. 원문의 임상 의미를 추론하지 않는다.
- 확정은 PostgreSQL의 1B 접수 집합 잠금과 비교 대상 원행의 `FOR UPDATE NOWAIT` 안에서 다시 읽는다. 검체가 없는 원접수도 확인한다. 관련 원행·버전·미결과 신규 집합이 바뀌면 409로 전체를 중지한다. 정상 수기 반복은 기존 확인 절차를 따른다. 원행·검체·이관 묶음·할 일·성공 감사를 같은 트랜잭션으로 확정한다. 성공 감사는 기존 정보주체별 한 행이며 같은 환자의 두 회차는 한 감사에 배치 전체 건수를 기록한다. 완료된 폼은 소진한다. 감사 커밋 실패는 예약만 해제한다.
- 파일 처리·DB 대기는 동기 작업 스레드에서 처리한다. 1B 집합 잠금, 규칙 실행 순번과 감사 해시 순번은 유지한다. 다른 접수나 감사가 필요한 로그인 POST·쓰기는 이 순번에서 기다릴 수 있다. 장시간 DB 불능·연결 풀 고갈·실제 기기 장애에 대한 무중단 보장은 없다. 이전 앱과 혼용하지 않는다. DB 스키마와 권한은 변경하지 않았다.

## 독립 재시험

아래는 별도 Docker 프로젝트의 비공개 네트워크, 새 tmpfs PostgreSQL 16과 전용 시험 이미지용이다. 기존 DB·볼륨·장부 서버에 연결하지 않는다. 시험은 매번 전용 DB를 초기화한다.

```sh
set -eu
export CORIOPS_TEST_DB_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_hex(24))')"
project="excel2b-$(python3 -c 'import uuid; print(uuid.uuid4().hex)')"
override="$(mktemp)"
printf 'services:\n  test:\n    image: %s:test\n' "$project" > "$override"
compose2b() { docker compose --env-file /dev/null -p "$project" -f docker-compose.prototype.yml -f "$override" --profile test "$@"; }
trap 'compose2b down -v --rmi local' EXIT
compose2b build test
compose2b run --rm test python -m pyflakes app tests migrations scripts
compose2b run --rm test python scripts/gen_docs.py --check
compose2b run --rm test python -m alembic heads
compose2b run --rm test python -m pytest -q tests/prototype/test_excel_safety.py tests/prototype/test_excel_import.py
compose2b run --rm test python -m pytest -q tests/prototype/test_correction_races.py -k pdf
compose2b run --rm test python -m pytest -q
```

1. [2B 시험](../tests/prototype/test_excel_safety.py)의 `logged`와 `another`는 합성 직원 두 명과 독립 엔진을 쓴다. 같은 폼, 같은 세션의 별도 폼, 두 직원, 두 앱으로 조직·CLO의 겹치는 파일을 동시에 확정한다. 한 요청만 303이고 경쟁 요청은 409 또는 소진 후 410이다. 수기 접수와 양방향으로 선행 감사 커밋을 지연해 후행 요청이 실제로 집합 잠금에 들어간 뒤 푼다. 수기가 후행이면 1B 별도 회차 확인 전까지 추가 행은 없다.
2. 단일 Uvicorn의 임시 루프백 리스너에서 파일 읽기 중단, 접수 집합 잠금, 감사 순번을 따로 지연한다. 해제 전 로그인 GET·엑셀 진입은 200, 다른 직원의 토큰 조회는 410이다. 파일 읽기 중 이전 폼 확정은 303이다. 확정 대기 중 동일 폼은 409다. 로그인 POST는 감사 순번을 직접 잠근 경우에만 해제 뒤 303이다.
3. 지연 제약 트리거로 실제 COMMIT을 실패시키고 별도 SQL로 이전 상태를 대조한다. PDF도 같은 검사를 수행하며 원회차 재조회 → 직접 재시도 한 번 → 중복 404를 확인한다. 응답 유실은 DB 확정 후 ASGI 전송을 끊어 주입한다. 재기동은 새 앱·엔진으로 검사한다. 실제 네트워크 단절이나 DB 호스트 강제 종료 시험은 아니다.
4. 브라우저에서는 위와 별도인 새 합성 DB와 개인 로그인 시험 앱, 전용 임시 프로필만 쓴다. `ledger_helpers.workbook_bytes`로 조직 한 행과 같은 행 두 개의 파일을 만든다. 읽기 전용 → 중복 보류 → 정상 파일 저장용 미리보기 → 다시 보기 → 다른 탭에서 로그아웃·다음 직원 로그인 → 이전 탭 확정 → 다음 직원 재대조·직접 확정 → 같은 파일 재업로드 순으로 확인한다. 각 단계에서 별도 SQL 연결로 다음을 확인한다.

```sql
SELECT (SELECT count(*) FROM exams), (SELECT count(*) FROM specimens),
       (SELECT count(*) FROM ledger_import_batches),
       (SELECT count(*) FROM access_logs WHERE target_type='excel_commit' AND outcome='OK');
SELECT e.source, e.version, b.accepted, a.detail_count, a.actor_id, a.subject_ref=e.patient_id::text AS same_subject
FROM exams e JOIN ledger_import_batches b ON b.id=e.import_batch_id
JOIN access_logs a ON a.target_type='excel_commit' AND a.subject_ref=e.patient_id::text;
```

합성 Chrome 실행에서 이전 탭은 403, 그때까지 네 건수는 모두 0이었다. 다음 직원이 다시 확인해 저장한 뒤와 같은 파일을 다시 올린 뒤 모두 1·1·1·1이었다. 원행은 IMPORT, 첫 버전 0, 감사 대상 UUID 일치와 다음 직원 귀속을 확인했다. 이 SQL은 빈 전용 DB의 단일 배치용이다. 실제 Windows Excel, 원내 교대·회차 증빙, 운영·법적 적합성은 미확인이다.
