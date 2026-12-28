# AGENTS.md — AI 코딩 도우미 작업 규칙

이 저장소에서 일하는 모든 AI 도우미(Claude Code, Codex 등)와 사람이 따르는 규칙이다. 목적·단계는 [ROADMAP.md](ROADMAP.md), 결정 기록은 [docs/open-questions.md](docs/open-questions.md)에 있다.

## 1. 절대 규칙 — 어기면 작업을 멈추고 사용자에게 묻는다

1. **실제 환자정보를 저장소·커밋·PR·이슈·채팅·스크린샷·테스트에 넣지 않는다.**
   - 이름, 차트번호, 주민번호, 연락처, 주소, 실제 검사결과는 모두 해당한다.
   - 시험·예시는 합성 자료만 쓴다. 이름은 `테스트…`·`합성…`, 차트번호는 `T-0001`처럼 만든다.
   - `.xlsx`·`.csv`·DB 덤프는 `.gitignore`로 막혀 있다. 이 규칙을 우회하지 않는다.
2. **의료 판단을 코드로 만들지 않는다.**
   - 진단, 결과의 임상 의미, 재검 필요 여부·주기는 원장이 정하고 사람이 입력한다.
   - 시스템은 상태·기한·누락만 계산한다.
   - 결과 코드의 의미·중요도를 임의로 채우지 않는다(Q19).
3. **조직검사 결과는 등록 코드 표기만 저장한다(A11).** 판독문 원문·자유서술을 저장하는 필드를 만들지 않는다.
4. **실행 중 외부 통신을 추가하지 않는다.**
   - 외부 API·CDN·텔레메트리·외부 LLM 호출을 넣지 않는다.
   - DB 외 발신은 `app.demo_server`·`app.ledger_server`가 막고 있으며, 이 차단을 풀지 않는다.
5. **비밀값을 커밋하지 않는다.** 비밀번호·토큰·`.env`가 대상이다. 접속 정보는 환경변수로만 받는다.
6. **접속기록·권한 이력·점검 기록은 추가만 한다.** UPDATE·DELETE 경로를 만들지 않는다(DB 트리거가 거부한다).

## 2. 구조

| 위치 | 역할 |
|---|---|
| `app/kernel/` | 공통 기능: 시계, 진료일 달력, 로그인·세션·권한(`auth.py`), 접속기록(`access_log.py`), 화면 공통(`web.py`). **업무 모듈을 import하지 않는다** |
| `app/modules/endoscopy_pathology/` | 조직검체·CLO·Stool 장부 업무. 라우트는 서비스(`manual_dashboard.py`)만 호출한다 |
| `app/main.py` | 조립 지점. DB 모드면 로그인·접속기록을 항상 켠다 |
| `migrations/` | Alembic. 스키마 변경은 반드시 새 리비전으로, downgrade도 작성한다 |
| `config/*.yaml` | 진료시간·수령시각·권한표·보관기간·엑셀 매핑. 숫자를 코드에 하드코딩하지 않는다 |
| `ontology/coriops.yaml` | 정식 도메인 모델의 원천. `docs/ontology.md`·`erd.md`·`state-machine.md`·`fhir-mapping.md`는 `scripts/gen_docs.py`로 만든 사본이며 직접 고치지 않는다. 테이블을 바꾸면 YAML도 함께 고친다(`test_ontology.py`가 검사) |
| `tests/prototype/` | pytest. 시계는 고정(`FixedClock`)하고, 화면은 실제 링크를 따라가 본다 |

새 업무 영역(Lab·검진·Recall)은 `app/modules/<이름>/`에 모듈로 추가한다. kernel에 업무 이름을 넣지 않는다.

## 3. 로컬 검사 — PR 전에 반드시 통과

```sh
python -m pip install '.[test]'
python -m pyflakes app tests migrations scripts
python scripts/gen_docs.py --check   # YAML을 고쳤으면 먼저 python scripts/gen_docs.py
# PostgreSQL 16이 필요하다. 로컬 설치 또는 Docker:
#   CORIOPS_TEST_DB_PASSWORD=<무작위 값> docker compose -f docker-compose.prototype.yml --profile test run --build --rm test
CORIOPS_TEST_DATABASE_URL=postgresql+psycopg://coriops_test@127.0.0.1:5432/coriops_test CORIOPS_TEST_ALLOW_RESET=1 python -m pytest -q
```

GitHub Actions(`.github/workflows/ci.yml`)가 PR마다 위 검사와 다음 합성 시험을 실행한다.

- `python scripts/ledger_smoke.py`는 루프백 장부에서 로그인·접수·엑셀 출력·접속기록을 확인한다.
- `python scripts/https_smoke.py`는 호스트 포트를 게시하지 않는 `docker-compose.https-test.yml`에서 Caddy 내부 TLS·HSTS, 허용·거부 PC와 실제 IP 기록을 확인한다. [격리 리허설](docs/https-rehearsal.md)은 TECH 검증에 한정한다. 원내 HTTPS 배포는 미구현이며 현장 OPS 확인이 필요하다.
- `python scripts/verify_backup.py`는 합성 DB 암호화 백업·복원을 확인한다. 별도 Windows 작업에서는 PDF 추출과 출력 승인 폴더·junction 거부 시험을 실행한다.
- `python scripts/restore_rehearsal.py`는 별도 작업에서 main·#35·#36의 실제 서버로 [복원본 봉인과 외부 근거 대조](docs/restore-isolation-4a.md)를 확인한다. 합성 환경 전용이며 결과는 항상 `HOLD_EXCEL`이다.
- `python scripts/cutover_rehearsal.py`는 별도 작업에서 #29~#35와 현재 서버로 [이관 전 앱 중지·재접속 통제와 새 앱 기동](docs/migration-cutover-4b.md)을 확인한다. 합성 환경 전용이며 운영 준비 절차에는 연결하지 않았다.

빨간 CI는 병합하지 않는다. 시험을 건너뛰거나 지워서 통과시키지 않는다.

## 4. 작업 방식

- **PR 하나에 목적 하나.** 문서·설정·코드가 함께 바뀌면 같은 PR에서 맞춘다.
- **결정은 기록한다.** 사용자 결정은 `docs/open-questions.md`의 A번호, 미결 질문은 Q번호, 명세 충돌은 `docs/conflict-resolution.md`의 D번호로 적는다. 번호를 다시 쓰지 않는다.
- **검증 범위를 정직하게 적는다.** 실행한 것과 하지 않은 것(예: Docker 미실행)을 구분한다. 자동 시험 통과를 법적 적합성이나 원내 운영 준비 완료로 표현하지 않는다(TECH/OPS/LEGAL 구분).
- **화면을 바꾸면 실제 브라우저로 확인한다.** 링크·버튼을 눌러 보고, 필요하면 링크를 따라가는 시험을 추가한다.
- 코드 주석·문서는 한국어, 식별자는 영어로 쓴다. 기존 코드의 문체와 주석 밀도를 따른다.
- 새 패키지는 버전을 고정하고, 지정 스택 밖이면 PR에 이유를 적는다.

## 5. 개인정보 등급 (ROADMAP 9장)

| 등급 | 예 | 취급 |
|---|---|---|
| Green | 합성 환자, 랜덤 ID, 업무 유형, 익명 통계, 공개 자료 | 저장소·AI 사용 가능 |
| Yellow | 차트번호, 검사일+검사종류 조합, 세부 업무 로그 | 원내 DB에만. 외부로 보내지 않는다 |
| Red | 이름, 주민번호, 전화번호, 주소, 실제 진료기록·검사결과·처방 | 외부 AI·GitHub 금지 |
