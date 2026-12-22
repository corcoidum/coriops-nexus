# 장부 DB와 감사 자료 보호

합성 시험용 TECH 절차다. 실제 자료 이관·원내 배포·계정 발급·운영 백업 승인을 포함하지 않는다.

## 전용 PostgreSQL 16과 기동

- 기존 `CORIOPS_DB_PASSWORD`는 전용 PostgreSQL의 초기 관리자 암호다. 기존 볼륨에서 환경변수 변경으로 암호가 갱신되지 않는다. 앱과 백업에 각각 다른 새 무작위 값을 정해 `CORIOPS_APP_PASSWORD`, `CORIOPS_BACKUP_PASSWORD`로 제공한다. 관리자와 준비 작업의 환경은 Docker 관리자에게 보인다. 설정·Docker 소켓·호스트 접근권을 제한하고 렌더링된 Compose 설정을 기록하지 않는다.
- DB healthcheck → 일회성 `prepare` 성공 → `ledger` 순서다. 신규 빈 DB 또는 이 저장소의 0005 전용 DB만 대상으로 한다. 공유 클러스터에서 실행하지 않는다. 전용 DB 외 기본 postgres/template1의 PUBLIC 접속도 차단한다. 알 수 없는 표나 버전, 충돌하는 역할이면 시작을 중지한다. 준비가 끝난 컨테이너도 관리자만 다룬다.
- 초기 관리자가 한 트랜잭션에서 역할·소유권을 준비한다. 로그인 불가 `nexus_migrator`로 전환해 Alembic을 실행하고 표별 권한을 설정한다. 기존 행은 그대로 두고 재실행 시 두 계정의 암호를 로그인으로 확인한다. 자동 암호 교체는 하지 않는다.
- `nexus_app`은 업무별 DML만 쓴다. 접속·점검·권한·출력 이력은 SELECT/INSERT만 허용한다. `nexus_backup`은 덤프용 SELECT만 가진다. 새 표와 함수는 기본 거부이므로 권한표와 시험을 함께 갱신한다. 앱은 권한 상승, 임시 표, DDL, 마이그레이션을 할 수 없다. 앱 침해 시 허용된 조회·추가는 여전히 가능하다.
- 기존 데이터 전환 전에는 쓰기를 중단하고 격리 복원 검증과 버전 호환성 확인을 별도 승인받는다. 준비 실패 시 트랜잭션이 취소된다. 앱을 중지한 채 설정과 버전을 확인하고 수정 후 준비부터 재시도한다. 성공 후 복귀가 필요하면 현재 자료를 보존하고 전환 전 검증된 사본을 별도 환경에 복원해 이전 버전과 대조한다. 전환 이후 기록을 누락하지 않도록 수동 대조 전에는 쓰기를 재개하지 않는다. 운영 볼륨 삭제·자동 downgrade·슈퍼유저 앱 재기동은 하지 않는다.

## 독립 합성 검증

```sh
python scripts/ledger_smoke.py
python scripts/https_smoke.py
python scripts/verify_backup.py
```

신규 장부와 HTTPS는 준비 후 앱 계정으로 최초 직원·로그인·접수를 확인한다. 백업 호환 시험은 임시 DB에서 관리자 소유 0005 합성 자료를 만든 뒤 전환과 재실행, 권한 거부(SQLSTATE 42501), 감사 실패 시 업무 롤백, 읽기 계정 덤프와 별도 합성 DB 복원을 확인한다. 복원 시험의 키 마운트·관리자와 운영 키 보관은 별개다. 보관 기간, 주기, 복구 목표는 확정하지 않는다.

## 외부 감사 기준

점검 화면의 같은 DB 안 기록과 별도로, 담당자가 앱·DB에 마운트되지 않은 독립 매체에 최신 기준을 보관한다. 매체와 최신 파일 목록은 별도 관리자 또는 쓰기 방지 매체가 통제해야 한다. 앱 호스트의 출력 폴더·동기화 폴더·저장소에 두지 않는다. 검증 명령은 읽기 계정으로 전체 체인을 한 SELECT에서 다시 계산하며 원문 없이 마지막 순번(1부터 연속인 행 수)과 해시만 내보낸다. 아래는 POSIX 셸 예시다. Windows에서는 표준입출력 인코딩과 ACL을 별도 검증한다.

```sh
audit() { docker compose -f docker-compose.ledger.yml run --rm -T --no-deps audit "$@"; }
# 최초 한 번만, 별도로 검증한 이력에서 시작한다. 빈 체인은 거부된다.
audit issue | python -m scripts.audit_checkpoint store "$MEDIA/first.json"
audit compare < "$MEDIA/first.json"
# 기존 기준 대조에 성공한 동일 스냅샷으로 다음 기준을 새 파일에만 저장한다.
audit advance < "$MEDIA/first.json" | python -m scripts.audit_checkpoint store "$MEDIA/next.json"
```

MATCH는 동일, APPENDED는 기존 순번까지 일치하고 이후 정상 추가다. TAIL_MISSING은 기준보다 짧은 정상 체인, MISMATCH는 체인 또는 해당 순번 해시 불일치다. NO_BASELINE·INVALID_BASELINE·파일 없음·명령 실패도 통과가 아니다. 실패하면 원본과 기존 매체를 보존하고 담당자에게 인계한다. issue로 재설정하지 않는다. 최초 기준 이전 조작, 최신 기준 이후 추가됐다 사라진 행, 기준 매체까지 교체할 수 있는 관리자, 허위 신규 행은 검출을 보장하지 않는다. 점검 주기와 매체 보관·인계는 현장에서 결정한다.
