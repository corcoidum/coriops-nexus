# 혈액 결과 회차 대조와 위급 검토 1A

## 변경 전 계획

기준은 Draft #27의 9eaaacee547b692679d3a111d36bf4d2c9730057이다. 합성 자료로만 검증한다.

1. PostgreSQL과 두 로그인에서 같은 날 다른 분류의 PDF 오연결, 감사 실패 후 종결을 먼저 재현한다.
2. 결과 입력과 독립된 원의뢰 자료를 대조해 회차별 접수번호를 고정한다. 수기·PDF 저장은 같은 검증과 version 조건으로 처리한다.
3. 검토자·시간과 선택·보고 이력을 보존한다. 미검토, 미보고, 오래된 화면의 종결을 거부한다.
4. 0006 다음 단일 이관, 권한과 백업 검사를 갱신하고 전체 시험·스모크·브라우저로 검증한다. 중복 접수와 검체 인계는 1B에 남긴다.

## 재현과 판정

| 합성 시나리오 | 기준 커밋에서 재현 | 변경 후 |
|---|---|---|
| 같은 환자·날짜의 단독과 복합 접수에 복합 PDF 1개 | 양쪽 확정 가능, 단독 303 저장 뒤 복합 409 미수신 | 단독은 버튼 없음·직접 확정 422, 복합만 303. 별도 연결에서 수신 여부와 성공 감사 1개 대조 |
| A가 위급 항목 표기 중 감사 실패 | 500 후 B가 303 종결, A 재시도 400 | PostgreSQL 지연 트리거로 COMMIT 실패 500, 변경과 감사가 모두 롤백됨. B의 v2 종결 400, A 재시도 303 |
| 선택과 보고 변경 | 이전 화면의 버전 검사 없음 | Hb만 1건 보고한 v4를 v2에서 종결하면 409. AST 추가 후 2건 전체 재보고 전 종결 불가. 두 보고 이력 보존 |
| 독립 앱·DB 연결 2개의 동시 검토 | — | 같은 v2에서 303 한 건과 409 한 건, 감사와 업무 이력 각 한 건 |

## 처리 경계

- 합성 원의뢰 표 `lab_orders`는 앱이 작성하지 않는다. 회차 UUID와 씨젠 접수번호는 각각 유일하다. 합성 시험의 원의뢰 작성자는 접수 또는 결과 입력과 독립적으로 UUID·차트·성명·접수일·분류 집합·번호를 제공한다. 실제 연계 수단은 미구현이다. 결과지에서 원의뢰를 생성하지 않는다.
- 접수 시 원의뢰 UUID를 입력하거나 발급된 회차를 원의뢰에 기록한다. 번호는 선택이다. 번호가 비어 있어도 이미 존재하는 UUID의 원의뢰와 차트·성명·접수일·분류가 다르면 저장 전 422로 거부한다. 일치하거나 아직 원의뢰가 없으면 번호를 비워 미결로 둔다. 접수 조회 후 뒤늦게 등록한 원의뢰가 다르면 사후 연결과 결과를 보류한다. 회차를 정정하거나 재배정하는 절차는 미구현이다. 나중에 번호를 고정할 때도 같은 독립 근거를 요구한다. 근거가 없거나 다르면 기존 회차를 유지하고 원의뢰 담당자와 대조한다. 대조표를 앱에서 수정하거나 다른 회차에 번호를 옮길 수 없다.
- PDF와 수기 모두 고정된 번호와 원의뢰를 다시 확인하고 접수일 ≤ 보고일 ≤ 한국 기준 오늘을 요구한다. PDF의 명시적 분류·회차가 있으면 추가 대조한다. 등록된 머리글은 일반·전각 콜론과 혼용을 인식하고, 빈 값·해석 불가 배치·중복 충돌·불일치 시 미리보기 확정과 직접 저장 모두 거부한다. 없으면 유일한 원의뢰 연결이 필요하다. 수치로 분류를 추측하지 않는다. 필수 정성 결과 누락은 거부한다. 추가 간염 검사는 L15대로 원의뢰를 대조한 수기 경로에서 별도 확인한다.
- 위급 여부는 H/L 유무와 무관하게 `lab.critical_mark` 담당자가 명시한다. 선택한 경우 전체 항목을 `ledger.result` 담당자가 보고한 뒤 확인한다. 추가 선택 시 이전 보고를 이력에 남기고 전체 재보고를 요구한다. 선택 해제 요청은 409로 거부해 기존 선택·보고를 보존한다. 정정 승인·해제 기능은 미구현이다.
- `lab_cases`의 검토자·시각과 검토·보고 이력을 업무 변경 및 감사와 함께 저장한다. 실패·응답 유실 시 새 화면에서 단계와 버전, 감사 및 원의뢰를 먼저 대조한다. DB의 기존 version 조건부 쓰기에 화면 버전 검사를 추가했다.

## 이관과 복구

- 단일 계보 `0005_lab_cases → 0006_export_actor → 0007_lab_safety`. 준비는 빈 DB와 각 버전의 정확한 표 목록만 허용한다. 기동은 0007과 원의뢰 조회 전용 앱 역할을 요구한다. 복원 리허설에서 시험용 표 포함 22개 표 및 10개 보호 트리거를 확인한다.
- 과거 검토자를 추정하지 않는다. 검토 근거 없는 기존 확인 건은 정정 검토 전 보류한다. 기존 미보고 위급 알림은 유지한다. 미검토 건의 구버전 표기·보고는 재검토 시 이력에 보존한다. 기존 결과가 없는 건은 별도 원의뢰가 있어야 입력할 수 있다.
- 0006 downgrade는 원의뢰와 검토 이력을 제거한다. 폐기 가능한 시험 DB에만 사용한다. 복구는 쓰기를 중단한 뒤 별도 격리 환경에 검증한 사본을 복원하고 전환 후 접수·결과·검토·보고·감사까지 독립 대조한다. 미해결이면 엑셀을 유지한다.
- 대표님 미결은 [Q25·Q26](open-questions.md)이다. 실제 PDF·원의뢰 공급, 원내 Windows·네트워크·권한 운영, 의료 정책·법적 적합성은 검증하지 않았다.

## 독립 재시험

로컬 Docker와 Python 3.12, 프로젝트의 PyYAML 6.0.3을 사용한다. 아래 명령은 새 프로젝트와 tmpfs DB를 사용한다. 새 시험용 셸에서 실행한다.

```sh
set -eu
export CORIOPS_TEST_DB_PASSWORD="$(python -c 'import secrets; print(secrets.token_hex(24))')"
project="lab1a-$(python -c 'import uuid; print(uuid.uuid4().hex)')"
override="$(mktemp)"
printf 'services:\n  test:\n    image: %s:test\n' "$project" > "$override"
compose_lab() { docker compose --env-file /dev/null -p "$project" -f docker-compose.prototype.yml -f "$override" --profile test "$@"; }
trap 'compose_lab down -v --rmi local' EXIT
compose_lab build test
compose_lab run --rm test python -m pyflakes app tests migrations scripts
compose_lab run --rm test python scripts/gen_docs.py --check
compose_lab run --rm test python -m pytest -q tests/prototype/test_auth_access_log.py -k 'lab or pdf or blood'
compose_lab run --rm test python -m pytest -q
python scripts/ledger_smoke.py
python scripts/https_smoke.py
python scripts/verify_backup.py
```

합성 원의뢰 예시는 `tests/prototype/test_auth_access_log.py`의 `source_order`, `test_lab_late_order_repeat_manual_dates_and_reference`에서 확인한다. 회차별 접수번호와 날짜·분류가 다른 시험을 분리한다. 기존 미결 자료를 시험용으로 재사용하지 않는다. 브라우저에서는 메모리 시연의 결과 미수신 6번을 선택해 원의뢰 번호 `TEST-L00006`과 해당 분류를 대조할 수 있다.
