# 엑셀 미리보기와 가져오기 2B

기준은 Draft #31 `corcoidum/nexus-corrections-2a`의 `99638c6c9631062d8a38317752e068c58a995859`이다. [1A](lab-safety-1a.md)·[1B](intake-handoff-1b.md)·[2A](corrections-2a.md)와 양끝을 포함하는 [기간 대조](ledger-app.md#수기-장부-병행-검증-stage-p-3단계)를 유지한다. **기존 엑셀과 HOLD_EXCEL 유지. 실자료·운영 전환 금지.** Q25~27, 정정의 승인·해제와 의료 판단은 미결이다.

## 화면과 교대

| 목적 | 직원이 확인할 일 | 서버 경계 |
|---|---|---|
| 기간 대조 | 원접수로 정한 검사일 범위와 조직검체 또는 CLO 파일을 대조한다. 이전 미결도 별도 확인한다. | `POST /ledger/reconcile`은 원래 기간 비교와 원장부 링크를 유지한다. |
| 파일 미리보기 | 자동 시트 선택 또는 단일 장부로 읽는다. 신규 후보와 차이·오류를 살핀다. 전체 날짜 누락은 기간 대조에서 확인한다. | `POST /ledger/preview`는 저장용 폼을 발급하지 않는다. 두 읽기 전용 경로 모두 조회 감사만 남긴다. |
| 저장용 가져오기 | 격리 합성 시험에서만 별도 파일 선택 → 신규 건수·제외·차이 확인 → 직접 확정한다. ‘발급 당시 미리보기 다시 보기’는 최신 원행·후보가 그대로일 때만 발급 당시 분류와 버튼을 표시한다. | 기본 서버·로그인 없는 시연은 발급·조회·확정을 모두 거부한다. 개인 로그인과 감사 DB가 있는 시험 앱만 조립 시 `synthetic_imports=True`를 지정한다. HTTP·환경변수로 켤 수 없다. |

- 공용 PC 교대 시 기존 탭을 모두 닫고 로그아웃한다. 다음 직원은 본인 계정으로 로그인해 **원접수부터 다시 대조**한다. 이전 화면이 이미 표시한 내용은 서버가 원격으로 지울 수 없다. URL 복사·이전 탭·다른 로그인으로 넘기지 않는다.
- 오류·응답 유실·재시작이면 **자동 재전송 금지**. 오류 탭의 새로고침·뒤로 가기 재제출도 피한다. 새 창에서 원장부를 재조회한다. 410만으로 저장 여부를 판단할 수 없다. 대조 번호와 기존 엑셀을 보존하고 원접수의 장부·검사일·회차와 시트 순번·행, 시도 계정·시간·건수, 중지 시각, 담당자와 다음 조치를 원내 수기 인수 기록에 남긴다. 다음 직원은 원본과 대조한 뒤 미확인 항목과 다음 조치를 되읽는다.
- 권한자가 원장부의 동일 회차·이관 묶음·인계 증빙을 재조회한다. 개인정보 책임자가 별도로 성공 감사의 직원·환자 UUID·건수와 대조한다. 같은 직원·시각·건수만으로 묶음을 특정하지 않는다. 이관 묶음 ID는 이번 감사의 직접 외래키가 아니다. 저장 확인 건은 재등록하지 않는다. 미저장이 확인된 경우에만 유효한 본인 폼을 직접 재시도하거나 새로 대조한다. 불일치·미확인이 남으면 중지를 유지한다.

### 확정 화면과 저장 확인

- 기간 대조에서 선택한 날짜는 저장 범위를 제한하지 않는다. **파일 전체**에서 신규로 분류한 장부·검사일 범위와 각 시트 순번·행·검사일을 원본과 맞춘다. 차트는 끝 두 자만 표시하고 두 자 이하는 전부 숨긴다. 같은 끝자리도 구별하도록 앱 실행 중에만 유효한 키로 표식을 만든다. 표식만으로 대상을 확정하지 않는다.
- 대조 번호는 이관 묶음에 미리 배정한 UUID의 첫 12자리다. 비밀 폼 값과 독립적이며 권한이나 조회 키로 쓰지 않는다. 짧은 번호가 겹치거나 원행이 불명확하면 저장을 중지한다. 제목·주소·감사에 대조 번호나 표식을 넣지 않는다.
- 성공은 DB와 감사 COMMIT 후 본인 세션·권한을 재확인한 해당 POST의 200 응답에만 표시한다. 발급 당시 대조 번호와 신규 건수를 맞춘다. 이전 알림 URL·GET·다른 탭은 성공 증빙이 될 수 없다. 브라우저에서 이전 화면이 남는 경우가 있어 교대 때 모든 탭을 닫는다.

## 기술 범위

- 저장용 `/ledger/import/preview`, `/review`, `/commit`은 POST만 쓴다. 각 요청의 CSRF, `ledger.view`, `excel.import`를 확인하고 처리 중 대기가 끝난 후 세션·활성 계정·권한을 재확인한다. 발급 직원 UUID와 세션마다 달라지는 CSRF의 결합 해시로 소유자를 구분한다. 미리보기 키는 난수의 해시로 메모리에만 둔다. 원문은 숨은 폼 값으로만 전달하고 URL·리다이렉트·오류·감사에 넣지 않는다. 기본 기동의 Uvicorn 접근 로그 비활성화와 no-store를 유지한다. 요청 본문을 별도 기록하지 않는다.
- 만료는 발급 후 15분이며 다시 봐도 연장하지 않는다. 앱당 최대 16개이며 재기동·다른 인스턴스에서는 다시 발급해야 한다. 만료 항목은 후속 발급 시 정리한다. 새 발급의 파싱·감사 커밋·렌더링이 실패해도 기존 폼을 교체하지 않는다. 발급·예약·해제 외에는 미리보기 잠금을 잡지 않는다.
- 저장할 때 모든 시트의 같은 장부·번호를 함께 확인한다. 번호가 비면 같은 장부·차트·검사일에서 양쪽의 알려진 검사종류를 대조한다. 번호가 둘 다 다르거나 서로 다른 검사종류로 구분되는 별도 회차를 일괄 금지하지 않는다. 파일 내 중복은 첫 행도 보류한다. 번호 유무 혼재로 구분 불가, 이름 충돌, 하나의 원접수에 여러 후보 또는 여러 원접수에 하나의 후보, 정정 미결과 일치, 형식 오류는 신규가 섞여도 배치 전체를 보류한다. 단일 무번호 원접수와 유일한 번호 행은 차이로만 표시하고 번호를 채우지 않는다. 제외된 요약 시트·결과 검토·미확인 열은 별도 원본 확인 대상이다. 원문의 임상 의미를 추론하지 않는다.
- 확정은 PostgreSQL의 1B 접수 집합 잠금과 비교 대상 원행의 `FOR UPDATE NOWAIT` 안에서 다시 읽는다. 검체가 없는 원접수도 확인한다. 관련 원행·버전·미결과 신규 집합이 바뀌면 409로 전체를 중지한다. 정상 수기 반복은 기존 확인 절차를 따른다. 원행·검체·이관 묶음·할 일·성공 감사를 같은 트랜잭션으로 확정한다. 성공 감사는 기존 정보주체별 한 행이며 같은 환자의 두 회차는 한 감사에 배치 전체 건수를 기록한다. 완료된 폼은 소진한다. 업무 롤백이나 PostgreSQL의 명시적 지연 제약 거부는 재대조 후 사용자가 직접 재시도한다. COMMIT 반환 직후 예외, 연결 단절과 결과 불명은 이전 폼을 폐기한다.
- 합성 저장 경로만 앱당 확정 2건까지 예약한다. 초과 요청은 업무 연결 획득 전에 409로 거부한다. 인증용 연결은 여전히 필요하다. 확정 트랜잭션은 잠금별로 6초 한도를 둔다. 두 수치는 `config/ledger_app.yaml`의 시험값이며 전체 요청 지연의 상한이나 현장 기준이 아니다.
- 규칙 설정은 최상위 COMMIT 뒤에만 동기화 완료로 보고한다. 규칙 UUID와 후보·키·열린 할 일은 규칙 잠금을 얻은 연결에서 읽는다. 이전 전체 목록으로 새 미회신을 자동 해소하지 않는다. 기처리 할 일을 소급해 열거나 변경하지 않는다.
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
compose2b run --rm test python -m pytest -q tests/prototype/test_excel_safety.py tests/prototype/test_excel_import.py \
  tests/prototype/test_excel_boundaries.py tests/prototype/test_excel_concurrency.py
compose2b run --rm test python -m pytest -q tests/prototype/test_correction_races.py -k pdf
compose2b run --rm test python -m pytest -q
```

1. [2B 시험](../tests/prototype/test_excel_safety.py)의 `logged`와 `another`는 합성 직원 두 명과 독립 엔진을 쓴다. 같은 폼, 같은 세션의 별도 폼, 두 직원, 두 앱으로 조직·CLO의 겹치는 파일을 동시에 확정한다. 한 요청만 200이고 경쟁 요청은 409 또는 소진 후 410이다. 수기 접수와 양방향으로 선행 감사 커밋을 지연해 후행 요청이 실제로 집합 잠금에 들어간 뒤 푼다. 수기가 후행이면 1B 별도 회차 확인 전까지 추가 행은 없다.
2. 단일 Uvicorn의 임시 루프백 리스너에서 파일 읽기 중단, 접수 집합 잠금, 감사 순번을 따로 지연한다. 해제 전 로그인 GET·엑셀 진입은 200, 다른 직원의 토큰 조회는 410이다. 파일 읽기 중 이전 폼 확정은 200이다. 확정 대기 중 동일 폼은 409다. 로그인 POST는 감사 순번을 직접 잠근 경우에만 해제 뒤 303이다.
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

## 보완 재시험과 관찰 결과

기준 `20352336da60d92f4db719299c083ae4102a016c`의 분류·화면·저장 동작을 재현하고 같은 합성 XLSX를 다시 사용했다. 추가 경합은 각 수정 직전과 직후를 비교했다. 기술 검증은 전용 tmpfs PostgreSQL 16.14, 별도 앱용 DB, 임시 Chrome 프로필과 루프백 Uvicorn에 한정한다.

| 시험 | 절차와 판정 |
|---|---|
| [장부·날짜](../tests/prototype/test_excel_boundaries.py) | 정상 시트 옆 CLO 탭에 조직 17열을 넣거나 결과 열을 뒤바꾼다. 저장됐던 오장부·종결은 차단되고 신규 원행·결과·성공 감사와 저장 키 발급은 0건이다. CLO 5열을 결과 유무별로 자동 저장한 뒤 같은 바이트를 조직으로 지정해도 추가 저장이 없다. 세 날짜 열에 각각 숫자와 문자열 `2026112`를 넣으면 11월 2일로 추정하지 않고 파일 전체를 보류한다. |
| 요약·반복 | 정상 조직 시트와 검사일·시행날짜만 있는 요약을 양쪽 순서로 올린다. 두 미리보기 모두 500에서 200으로 바뀌고 요약은 시트 순번으로 제외 안내한다. 실제 장부 중복 열은 전체 보류한다. 같은 날 같은 차트의 위 2회·대장 1회·CLO·Stool은 5건, 재업로드 신규 0건이다. |
| 기간 대조 | 위 번호 2건과 무번호 대장 1건에 무번호 위·대장과 독립 신규를 대조한다. DB에만 2건·보류 0건에서 DB에만 0건·보류 2건, 동일 1건·차이 0건·신규 1건으로 바뀐다. 검사종류 미상은 3건 보류한다. 시트·행 역순, CLO 반복·이름 충돌·여러 번호와 한 무번호 후보에서도 임의 배정과 보류 원행 링크가 없어야 한다. |
| 직원 탭과 SQL | 서로 다른 달의 한 행, 같은 날 다른 대상, 두 달 두 행을 별도 탭에 발급하고 다시 본다. 동일했던 본문이 장부·위치·날짜·표식·대조 번호로 구분됐다. 2월 한 행과 8·9월 두 행만 각각 선택해 저장한 뒤 정상 혼합 5건을 저장했다. SQL에서 3개 묶음의 대조 번호와 1·2·5건이 각각 일치했다. 감사 행 수는 정보주체별로 1·2·1건이다. 조직 파일의 수동 CLO 선택은 차단됐다. 교대 후 이전 성공 URL로는 성공 표시가 없다. |
| [불명·낡은 폼](../tests/prototype/test_excel_safety.py) | 실제 COMMIT 직후 예외로 500을 만들거나 같은 CLO 파일의 다른 폼을 먼저 확정한다. 이전 폼 재조회에 저장 버튼이 없고 직접 확정해도 묶음·성공 감사가 더 생기지 않는다. 지연 제약 롤백은 직접 한 번 재시도하고 중복 제출을 거부한다. |
| [연결과 할 일](../tests/prototype/test_excel_concurrency.py) | 집합 잠금 7340013을 잡고 단일 Uvicorn에 서로 다른 15건을 제출한다. 이전에는 2초 안에 끝난 요청이 없었다. 보완 후 13건 거부·2건 대기 중 다른 직원의 엑셀 진입과 로그인이 가능했고 시간 초과 뒤 추가 저장은 없었다. 첫 동기화 중에는 격리 시험 DB에서 해당 확정 연결만 종료한다. 별도 결과의 규칙은 FAILED에서 SUCCEEDED, PATH.L03은 OPEN 1건이다. |
| 전체 재계산 | 두 직원과 앱 1개·2개, 조직·CLO 각각 첫 전체 실행 뒤 6분 전진한다. 미회신 두 행을 확정하면서 감사 순번 또는 지연 COMMIT을 잡고 다른 직원이 접수 화면 또는 전체 할 일에서 규칙 잠금 7340012를 기다리는지 확인한다. 수정 전 자동 해소 오판 8개 조합을 재현했다. 수정 뒤 롤백을 포함한 12개 조합에서 원행별 OPEN 1건과 다음 주기 링크를 확인했다. 회신한 행만 해소되고 롤백 시 잔존 0건, 직접 재시도 1회만 저장된다. DONE·DISMISSED도 보존한다. |

빈 전용 합성 DB에서 별도 읽기 연결로 아래를 대조한다. 행 수와 감사 건수 열을 서로 합산하지 않는다.

```sql
BEGIN READ ONLY;
SELECT left(replace(b.id::text, '-', ''), 12) AS ref, b.accepted, e.kind, e.exam_date, count(*)
FROM ledger_import_batches b JOIN exams e ON e.import_batch_id=b.id
GROUP BY b.id, e.kind, e.exam_date ORDER BY ref, e.exam_date;
SELECT detail_count, count(*) FROM access_logs
WHERE target_type='excel_commit' AND outcome='OK' GROUP BY detail_count;
SELECT e.id, r.rule_id, t.status, rr.status, count(*)
FROM exams e JOIN tasks t ON t.subject_id=e.id
JOIN rules r ON r.id=t.rule_id JOIN rule_runs rr ON rr.id=t.run_id
GROUP BY e.id, r.rule_id, t.status, rr.status;
ROLLBACK;
```
