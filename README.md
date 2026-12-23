# CoriOps Nexus v0.1

> **CoriOps Nexus = Clinic Operations Platform**
>
> CoriOps Nexus는 의원의 실제 업무 흐름과 규칙에 맞춘 **원내 맞춤형 Clinic Operations Platform**이다. 의원에 흩어진 데이터와 업무 규칙을 연결하고, 놓치면 안 되는 후속 업무를 찾아내고 추적한다.

- **업무 범위:** Endoscopy Scheduling(내시경 예약, ESops OS가 맡음·A39), Pathology / Specimen(병리·검체), Lab, Screening(검진), BMD / Vaccine / Recall, Task Center, Audit.
- **공통 기반·확장 범위:** PostgreSQL / Ontology, Rule Engine, Task Engine, 향후 AI Agent Tool Layer.
- **명시적 비범위:** PACS, DICOM storage/viewer(영상 저장·뷰어), EMR replacement(EMR 대체), insurance billing(보험 청구), prescription(처방), automated diagnosis(자동 진단).

이 범위는 플랫폼의 목표이며 각 기능의 구현 완료를 뜻하지 않는다. EMR은 진료 원본, 기존 PACS/DICOM 서버는 영상 원본을 맡고, Nexus는 원내 LAN에서 운영 업무를 관리한다. AI Agent Tool Layer는 권한·사람 승인·감사기록을 전제로 하는 향후 단계다.

[![CI](https://github.com/corcoidum/coriops-nexus/actions/workflows/ci.yml/badge.svg)](https://github.com/corcoidum/coriops-nexus/actions/workflows/ci.yml)

> 방향과 단계: [ROADMAP.md](ROADMAP.md) · AI 도우미·기여자 작업 규칙: [AGENTS.md](AGENTS.md)

최근 구현·실행 범위: [2026-11-05 진행 기록](docs/checkpoint-2026-11-05.md). 이전 인계: [2026-10-27](docs/checkpoint-2026-10-27.md).

현재 첫 구현은 내시경 검체 채취 → 수탁 의뢰 → 결과 수신 → 원장 확인 → F/U 등록을 관리하는 보조 업무대장이다. 진단·치료·F/U 주기는 원장이 결정한다. 조직검사 결과는 등록된 결과 코드(예: `TA#2(L)`)와 Sydney 등급만 구조화해 저장하고 판독문 원문은 저장하지 않는다(A11, 정식 앱 설계). 연락처, 주소, 주민등록번호, 보험정보는 저장하지 않는다.

**합성 자료로 업무 흐름을 확인한다.** 씨젠 자동 로그인·약어 자동 해석은 하지 않는다. 조직검체·CLO·분변잠혈·혈액 접수, 담당별 Task, 원본 기반 Recall 조회를 제공한다. 혈액 PDF와 수기는 [원의뢰 회차 대조와 위급 여부 검토](docs/lab-safety-1a.md)를 거친다. 원의뢰 공급은 합성 검증 전용이다. 결과 설명은 EMR에서 관리한다(A12).

```sh
docker compose -f docker-compose.prototype.yml --profile dashboard up -d --build dashboard
```

브라우저: <http://127.0.0.1:8765/dashboard> · [대시보드 사용법](docs/manual-dashboard.md) · [내부 보안 유지 제안](docs/privacy/internal-security-proposal.md)

**DB 저장 장부(A13):** 입력은 앱에서 하고 PostgreSQL이 원본이다. 기존 엑셀(Biopsy·CLO·Stool)은 가져오기·대조에, 엑셀 출력은 지정 원내 폴더에만 쓴다. `.env` 설정 후 `python -m scripts.ledger_start --approval /관리경로/approved.txt` → <http://127.0.0.1:8766/dashboard> · [장부 앱 사용법](docs/ledger-app.md). DB 모드에서는 개인 계정 로그인·접속기록이 항상 켜진다(첫 계정: `python -m app.manage create-staff`). 원장 결재 전에는 합성 자료로만 시험한다.

**검증 자료는 합성만 사용한다.** 메모리 시연은 재시작하면 초기화되고, DB 모드는 혈액을 포함한 장부·계정·처리·접속기록을 PostgreSQL에 저장한다. 실제 환자자료·원내 운영 전환에는 권한·보관·운영 검증이 별도로 필요하다. 아래 최초 Phase 설계 기록과 현재 구현을 구분한다. [17열 Excel 프로토타입](docs/excel-prototype.md)도 유지한다.

GitHub 저장소: [corcoidum/coriops-nexus](https://github.com/corcoidum/coriops-nexus). Phase 1은 확인 질문과 승인 후 시작한다.

2026-10-22 업무 확인: 씨젠의 환자별 전체 결과 공개 후 사무장·지정 직원 1명이 확인하고 필요한 내용을 원장에게 보고한다. 전건 원장 확인을 전제했던 YAML·상태 머신·R03은 [Q17의 후속 처리 기준](docs/open-questions.md)을 확인한 뒤 수정할 이전 검토안이다.

같은 날 제안한 씨젠 자동 조회·Excel 갱신 설계 [ADR-005](docs/decisions/ADR-005-seegene-excel-integration.md)는 보류한다. 환자별 다음 내시경 시점은 원장이 결정하며, 첫 화면에서는 사람이 그 날짜를 입력한다.

2026-10-25: 검진 혈액검체 결과 대장을 조직검체 대장과 별도 모듈(`app/modules/screening_lab/`)로 진행한다. 원내 실제 서식(제목 줄 + 12열, A19)으로 합성 Excel 프로토타입을 구현했다. [계획·확정 사항](docs/blood-ledger-plan.md)

## 먼저 검토할 문서

1. [명세 충돌 8개와 결정 상태](docs/conflict-resolution.md)
2. [Phase 1 전 확인할 질문](docs/open-questions.md)
3. [Phase 0 검증 보고](docs/phase-0-report.md)
4. [결과 코드 목록 초안](config/result_codes.yaml), [데이터 사전](docs/ontology.md), [ERD](docs/erd.md), [단계](docs/state-machine.md), [Rule](docs/rules.md)
5. [서비스·권한·트랜잭션 설계](docs/architecture.md)
6. [개인정보 대응표](docs/privacy/compliance-matrix.md), [보유·파기 초안](docs/privacy/retention-policy.md)
7. [확장 계약·Phase Gate](docs/roadmap.md), [검증 계획](docs/verification-plan.md)

`ontology/coriops.yaml`이 클래스·속성·enum·관계·FHIR 대응·단계의 단일 원천이다. `docs/ontology.md`, `erd.md`, `state-machine.md`, `fhir-mapping.md`는 `python scripts/gen_docs.py`로 만들며 직접 고치지 않는다. 시험(`tests/prototype/test_ontology.py`)이 YAML·코드 테이블·생성 문서의 일치를 검사한다. 이전 검토안(0.1-design.2)은 [docs/archive](docs/archive/ontology-0.1-design.2.yaml)에 있다. `config/`의 진료일·업무·권한·입력 제한을 실행 시 읽으며, 가정·승인 상태는 운영 정책의 확정과 구분한다.

## 지정 기술 스택

Python 3.12 / FastAPI / SQLAlchemy 2.0 / Alembic / Pydantic v2 / PostgreSQL 16 + psycopg 3 / Jinja2 + HTMX + Alpine.js / APScheduler / holidays / openpyxl / argon2-cffi / pytest / Docker Compose + Caddy. 현재 구현 단계에서는 SQLite·Redis·외부 API·AI 기능을 추가하지 않는다.

Alembic은 DB 구조 변경을 순서가 있는 파일로 관리하는 도구다. Phase 1에서 `upgrade`로 적용하고 `downgrade`로 되돌리는 과정을 PostgreSQL에 검증한다.

선언형 상태 머신은 상태 전이를 조건문 곳곳에 흩어놓지 않고 표로 정의한다. 공통 Engine이 표의 권한·사유·조건을 검사해 변경과 감사기록을 한 트랜잭션에 저장한다.

## 지금 가능한 확인 — Windows PowerShell

저장소를 받은 폴더에서 실행한다. Python·패키지·DB가 없어도 설계 문서를 확인할 수 있다.

```powershell
Get-Content -Encoding UTF8 .\docs\phase-0-report.md
Get-Content -Encoding UTF8 .\docs\conflict-resolution.md
Get-Content -Encoding UTF8 .\docs\open-questions.md
Get-Content -Encoding UTF8 .\ontology\coriops.yaml
docker version
```

합성 시연은 `docker-compose.prototype.yml`, DB 저장은 `docker-compose.ledger.yml`을 사용한다. DB 장부의 Alembic 0001~0008과 upgrade/downgrade 시험을 유지한다. [수기 접수와 조직 인계 1B](docs/intake-handoff-1b.md)에서 새 요청과 재전송의 차이를 확인한다. 전체 검증 계획은 [검증 계획](docs/verification-plan.md)을 참고한다. 암호화 백업·복원은 [독립 합성 리허설](docs/backup-rehearsal.md)로 확인한다.

## 테스트 DB 보호

전체 pytest는 테이블을 초기화한다. 운영 DB 설정이 있는 터미널에서 실행하지 않는다. Compose의 `test` 서비스는 전용 URL과 초기화 허용을 내부에서 설정하며 운영 볼륨을 쓰지 않는다.

로컬 PostgreSQL 16을 직접 쓰는 경우, 시험 전용 `coriops_test` 사용자·DB를 준비한 뒤 PowerShell에서 실행한다. 비밀번호는 시험 DB의 `PGPASSWORD` 환경변수로 전달한다.

```powershell
$env:CORIOPS_TEST_DATABASE_URL = 'postgresql+psycopg://coriops_test@127.0.0.1:5432/coriops_test'
$env:CORIOPS_TEST_ALLOW_RESET = '1'
python -m pytest -q
```

`CORIOPS_DATABASE_URL`이 위 시험 URL과 다르거나, 초기화 허용이 없거나, 사용자·DB 이름이 `coriops_test`가 아니면 수집 전에 중단한다. URL 쿼리와 외부 DB 주소도 허용하지 않는다. 앱 실행용 환경과 시험용 환경을 별도 터미널에서 관리한다.

## 배포 전에 확인할 운영 절차 — 아직 실행하지 않음

Phase 5에서 Caddy `tls internal`로 원내 인증서를 발급하고 HTTP를 HTTPS로 리다이렉트한다. 다른 업무 PC에는 **공개 루트 인증서만** 전달한다. 원장이 대조한 SHA-256 지문과 일치하는지 확인한 후 `certlm.msc` → 신뢰할 수 있는 루트 인증 기관 → 인증서 가져오기를 사용한다. 개인키·CA 키는 배포하지 않는다. 실제 SAN/서버 주소로 접속해 인증서 경고 없음·리다이렉트·쿠키 속성을 검증한다. [Caddy 공식 문서](https://caddyserver.com/docs/automatic-https)

서버 주소·업무 PC IP·방화벽·루트 신뢰·백업 매체·복원 리허설은 원내 운영 증거가 있어야 완료다. 자동 테스트 성공만으로 LAN 배포 또는 법적 적합성을 완료 처리하지 않는다.

개발·시연은 이름이 `테스트`로 시작하는 합성 데이터만 사용한다. 개인정보 문서는 **법률 자문이 아닌 초안이며 원장 결재·확인이 필요**하다.
