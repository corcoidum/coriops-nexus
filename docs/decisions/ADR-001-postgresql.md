# ADR-001: PostgreSQL 16과 DB 역할 분리

상태: 전용 PostgreSQL 장부의 합성 검증용 구현. [기동·역할·복귀](../db-protection.md) 참조. 운영 전환은 미승인.

## 문제와 결정

결과 상태·범용 관계·JSONB 감사기록과 DB 권한 통제를 한 저장소에 유지한다. 지정 스택 PostgreSQL 16 + SQLAlchemy 2.0 + psycopg 3 + Alembic을 그대로 사용한다. 개발·테스트도 실제 PostgreSQL이며 SQLite로 대체하지 않는다.

DB 계정은 migrator(DDL 소유자), app(업무 DML, access_logs INSERT/SELECT만), backup(덤프용 읽기)으로 분리한다. runtime 컨테이너에 migrator 자격증명을 주지 않는다. PUBLIC의 schema CREATE·불필요한 함수 실행 권한을 회수하고 신규 테이블 default privileges도 검사한다. app의 로그 UPDATE·DELETE·TRUNCATE·테이블 소유·SET ROLE을 허용하지 않는다. 로그 만료 정리는 오프라인 유지보수 승인 작업이다.

DB 계정 분리는 앱 오류가 발생해도 권한 밖 SQL을 DB가 거절하도록 하는 경계다. 계정 이름만 나누고 app을 테이블 소유자로 두면 효과가 없으므로 실제 권한 오류를 테스트한다. [PostgreSQL 16 GRANT](https://www.postgresql.org/docs/16/sql-grant.html)

## 장부 구현의 기술 결정과 잔여 위험

이 절은 합성 검증 환경의 기술 선택을 기록한다. 운영 승인과 보관 정책은 [Q06·Q22~Q24](../open-questions.md)에 남아 있다.

- 전용 클러스터의 초기 관리자 `coriops`는 기존 볼륨과 역할 소유권을 유지하고 준비 작업에서 역할 생성·기존 객체 이관을 수행해야 하므로 남겨 둔다. 상시 장부 앱에는 이 암호를 주지 않는다. 관리자와 Docker 제어권을 가진 사람은 준비 컨테이너의 환경을 볼 수 있고, 트리거·권한을 바꾸거나 감사 체인 전체를 다시 쓸 수 있다. 로그인 불가 소유자 역할로 전환해도 초기 관리자의 권한은 사라지지 않는다.
- 별도 `audit` 명령은 이미 감사표 SELECT가 있고 INSERT·DDL이 없는 `nexus_backup`으로 대조한다. 앱의 추가 권한이나 관리자 자격증명을 검증기에 주지 않는다. 이 계정은 덤프용으로 다른 업무표도 읽을 수 있으므로 유출 시 조회 범위가 넓다. 검증기가 DB와 독립적으로 신뢰하는 값은 관리자가 따로 보관하는 최신 기준이다.
- 외부 기준은 마지막 순번과 해시만 담는다. 최초부터 기준 순번까지의 재계산과 기준 해시 비교로 해당 범위의 재작성·누락을 탐지하고 이후 정상 추가를 허용한다. 발급 전 조작, 기준 이후에 추가됐다 사라진 행, 내용이 허위인 정상 형식의 추가, 기준 매체·최신 목록까지 교체한 경우는 보장하지 않는다. 별도 출력 이력 표나 엑셀 파일 내용 자체를 이 해시로 검증하지 않는다.
- 장부 전체 사본·재검 목록·종이 대장마다 출력 파일 한 건에 직원 UUID와 행 수를 저장한다. 같은 자료에서 얻은 환자 UUID별로 `EXPORT`를 남기고 각 행에 파일 총건수를 적는다. 같은 환자의 검사 여러 건은 한 번만 기록한다. UUID는 환자 표와 연결할 수 있어 보호 대상이다. 과거 해시 체인과 기존 차트번호 기록은 변경하지 않는다.

## 결과·검증

- UUID PK·JSONB·timestamptz·FK·CHECK·unique를 실제 DB에서 검증한다. 로그용 BIGINT 순번은 속성이며 PK는 UUID다.
- 시험 DB는 production과 별도 DB/볼륨으로 구성하고 호스트 포트를 노출하지 않는다. compose 안에서 pytest가 DB에 연결한다.
- Phase 1에서 up/down/up·3계정 권한을 검증한다. Phase 2에서 상태 직접 UPDATE·로그 변경 우회를 검증한다.
- 보유기간 만료 로그의 관리용 삭제와 app append-only는 별개다. 계정 추가가 필요하면 별도 ADR·승인 전에 제안한다.

새 production 패키지는 이번 Phase에서 설치하지 않았다. YAML 런타임 파서 PyYAML은 향후 설정 읽기에 필요한 작은 추가 의존성으로 제안하며 Phase 1에서 명시적으로 고정·검토한다.
