# 정정·취소 요청과 교대 대조 2A

## 직원 대조 순서

- DB 모드 홈의 **정정·취소 미결 및 원자료 대조** 또는 사이드바에서 `/corrections`를 연다. 원의뢰가 같은 UUID로 뒤늦게 들어와 차트·성명·원내일·분류 또는 이미 고정한 번호와 다르면 제출 전부터 중지한다. 대조표가 없는 번호 미상 신규 접수는 정상적인 번호 확인 대기다. 잘못 입력한 번호 한 번으로 기존 접수를 변경하지 않는다.
- 이전 확인이 있지만 검토 근거가 없는 회차는 확인 완료에 포함하지 않는다. 결과가 있고 검토 근거가 없으며 원의뢰가 없거나 과거 표기·보고·확인이 남은 경우를 이전 검토 근거 미확인으로 표시한다. 이관 연도와 검토자를 추정하지 않는다. 별도 1A 보류·미보고·재검토 경고가 겹칠 수 있다. 원회차에서 기존 확인과 보류 이전 비고, 검토·보고 이력을 권한 안에서 대조한다.
- 조직검체의 병 수 미상은 병 수를 기록한 다른 행과 구분한다. 검색에서 빠져도 대기 전체의 인계를 중지한다. 과거 인계 확인서는 원 처리자만 열 수 있다. 당시 합계를 현재 연결 검체의 병 수로 대신 쓰지 않는다.
- 원접수의 UUID·일자·차트·버전과 독립 근거를 대조한다. 실제 요청이면 **정정 요청** 또는 **취소 요청**을 선택하고 정해진 사유와 근거 종류를 남긴다. 원접수 한 건에 미결 하나만 둔다. 원자료의 이름·결과·자유서술을 이력으로 복사하지 않는다. 중지 건에 새 결과·인계·종결을 기록할 수 없다. 기존 위급 검토·보고는 계속한다. 실제 별도 회차는 1B의 반복 확인을 거친다.
- 다음 직원이 자신의 계정에서 **교대 인수**를 남긴 뒤 근거를 대조하고 **재확인 기록**을 남긴다. 추가 교대도 가능하다. 재확인은 수신·대조 사실만 남기며 승인·종결·위급 검토를 대신하지 않는다. 기존 업무 권한을 이용한 합성 시험 조건이다. 조회는 `ledger.view`, 상세 처리 이력과 쓰기는 추가로 혈액 `lab.critical_mark`, 그 외 `ledger.result`를 확인한다.

## 실패와 재개

1. 오류·무응답이면 처리를 중지하고 [수기 중지대장](lab-handover.md)에 기록해 인수를 확인한다. 오류 링크 또는 원장부 상세의 **정정·취소 요청과 교대 이력**에서 동일 UUID로 다시 조회한다. 서버가 존재를 확인하지 못하면 회차 링크를 표시하지 않는다.
2. 원본·버전·요청 UUID·이력·권한자의 감사를 대조한다. 폼 발급만으로 처리 완료를 판단하지 않는다. 동일 요청이 저장되어 있다면 재등록하지 않는다. 저장되지 않았음을 확인한 뒤에만 새 화면에서 다시 요청한다. 사후 불일치·검토 근거 누락·기존 보류·병 수 미상은 이력 테이블이 비어도 원자료를 조회해 **요청 미등록**으로 찾는다. DB가 중단됐거나 원자료에 단서가 없는 구두 요청까지 앱에서 찾아낼 수는 없다.
3. `form_events` 발급 시 계정·대상·원접수 버전·처리 순번·근거 상태를 고정한다. 제출은 폼 잠금과 원행 NOWAIT 잠금 후 대조한다. `correction_events` 추가, 원행 버전·변경 시각, 폼 완료와 성공 감사를 같은 트랜잭션에서 확정한다. 동일 계정·본문·대상의 완료 재전송은 최초 위치로 돌아간다. 기존 업무 데이터와 원의뢰·보류는 그대로 둔다. 권한자도 사건을 수정·삭제할 수 없다.
4. 0009에서 `0010_corrections`로 올린다. 새 사건이 있으면 0009 복귀를 차단한다. [기동 권한](db-protection.md)과 [복원 후 독립 대조](backup-rehearsal.md)를 확인한다. 0010을 읽지 못하는 앱을 혼용하지 않는다.

## 독립 재시험

Docker 로컬 엔진에서 새 프로젝트의 tmpfs PostgreSQL 16과 Python 3.12 시험 이미지만 쓴다. 아래 함수는 시험 서비스에만 적용한다. 실제 장부 설정·폴더·기존 DB를 사용하지 않는다.

```sh
set -eu
export CORIOPS_TEST_DB_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_hex(24))')"
project="corrections2a-$(python3 -c 'import uuid; print(uuid.uuid4().hex)')"
override="$(mktemp)"
printf 'services:\n  test:\n    image: %s:test\n' "$project" > "$override"
compose2a() { docker compose --env-file /dev/null -p "$project" -f docker-compose.prototype.yml -f "$override" --profile test "$@"; }
trap 'compose2a down -v --rmi local' EXIT
compose2a build test
compose2a run --rm test python -m alembic heads
compose2a run --rm test python -m pyflakes app tests migrations scripts
compose2a run --rm test python scripts/gen_docs.py --check
compose2a run --rm test python -m pytest -q tests/prototype/test_corrections.py tests/prototype/test_intake_handoff.py
compose2a run --rm test python -m pytest -q
python3 scripts/https_smoke.py
python3 scripts/verify_backup.py
```

- [2A 시험](../tests/prototype/test_corrections.py)은 같은 폼 재전송, 두 앱의 경쟁, 종결과 지연 COMMIT, 저장 실패, 응답 유실, 원행과 감사, 0009의 기존 발급·완료 폼을 검사한다. 응답 유실 단위 시험은 실제 커밋 뒤 Python 예외를 주입한다. [1A](lab-safety-1a.md)와 [1B](intake-handoff-1b.md) 회귀도 전체 시험에 포함한다.
- 전용 브라우저에서는 합성 직원 두 명으로 사후 원의뢰 불일치를 대조한다. 지연 트리거가 COMMIT을 거부하면 원접수 v1, 사건·성공 감사 0건이어야 한다. 새 화면에서 요청하고 다른 직원이 인수와 재확인을 마친 뒤에도 미수신 v4와 중지 상태를 유지한다. 사건·폼 완료·성공 감사를 각각 3건 확인한다.
- 별도 합성 DB에서 조직 1병과 2병을 인계한 뒤 시험용 원자료 한 건의 수량을 NULL로 바꾼다. 과거 확인서의 2건 3병과 미상 1건을 구분한다. 취소 요청 응답을 브라우저에 전달하지 않고 홈에서 다시 열어 요청 UUID와 성공 감사 한 건을 대조한다. 실자료에서 이 시험을 수행하지 않는다.

## 변경 전 계획

기준은 Draft #30의 1B `a10464da45436a1cd04fdaa616da926dad8c7e09`이다. [1A](lab-safety-1a.md)의 위급 검토·보고·보류와 [1B](intake-handoff-1b.md)의 접수 및 인계 대조를 유지한다.

1. 0009 뒤에 원접수와 직원에 연결된 추가 전용 이력을 둔다. 폼·버전·처리 순번을 대조하고 요청·중지·감사를 함께 확정한다.
2. 네 장부에서 정정·취소를 요청하고 교대 인수와 재확인 사실만 남긴다. 원의뢰 불일치, 기존 확인 근거 누락, 병 수 미상은 요청 이력이 없어도 원자료에서 다시 찾는다. 예전 인계 합계는 원자료와 분리한다.
3. 격리 PostgreSQL에서 동시성·저장 불명·재조회·이관·권한·복구와 1A·1B 회귀를 시험한다. 별도 브라우저로 링크와 제출을 확인한다.

[Q25~27](open-questions.md)은 미결이다. 승인자 지정, 실제 변경·취소·해제, 의료 판단과 번호 재발급은 제공하지 않는다. 엑셀 미리보기·마감·재출력 개선은 후속 범위다.
