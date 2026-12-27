# Stage P 1단계 · 격리 HTTPS 리허설

**합성 자료 전용이다.** [ADR-003](decisions/ADR-003-tls-caddy.md)의 내부 TLS와 업무 PC 접속 제한을 Docker 안에서 검증한다. [Stage P](../ROADMAP.md)의 실사용 선행 조건과 Q10의 원내 주소 결정은 열려 있다. 이 구성을 LAN에 게시하지 않는다.

## 실행과 판정 (TECH)

로컬 Docker 엔진과 Compose v2 이상, Python 3.12가 필요하다. 이미지·패키지 다운로드는 설치 단계에서만 필요하다. 저장소 루트에서 실행한다. Windows PowerShell에서는 `python` 대신 `py -3.12`도 쓸 수 있다.

```sh
python scripts/https_smoke.py
```

스크립트는 비어 있는 env 파일, 무작위 프로젝트 이름과 일회용 암호를 쓴다. 컨테이너를 시작하기 전에 망 분리, 포트 게시 여부와 리허설 모드를 검사한다. 호스트에 포트를 열지 않으므로 PC 브라우저에서 직접 접속할 URL은 없다. 기존 시연(127.0.0.1:8765)과 [로컬 장부](ledger-app.md)(127.0.0.1:8766)는 별도 구성이다.

| 검사항목 | 통과 조건 |
|---|---|
| TLS | HTTP 308로 같은 경로의 HTTPS로 전환한다. 시험용 공개 루트로 호스트 이름과 인증서 체인을 검증한다. 루트가 없으면 검증에 실패한다. 다른 Host와 관리 API 접속을 거부한다. |
| HSTS | `https://nexus.test`의 로그인 화면과 비허용 PC의 403 응답에 `Strict-Transport-Security: max-age=300`이 한 번만 있다. HTTP 308과 다른 Host·포트의 응답에는 없다. |
| 허용 PC 192.0.2.20 | 로그인과 첫 비밀번호 변경 후 CSRF 없이 등록하면 403이다. 정상 토큰으로 합성 조직검사 1건이 저장되고 LOGIN·CREATE 각 1건의 IP가 이 PC와 일치한다. |
| Host·Origin | 잘못된 포트의 Host 1건과 로그인 POST의 Origin 누락·null·다른 출처 3건은 모두 403이다. 허용 PC에 DENIED 4건이 남는다. |
| 큰 목록 | 합성 혈액 600회차의 `/lab`을 TLS로 5회 받아 회차 전체와 마지막 행, 화면 끝이 일치한다([큰 응답](large-response.md)). |
| 비허용 PC 192.0.2.42 | 허용 주소를 헤더에 넣어도 로그인 GET·POST 모두 403이며 세션이 없다. 이 PC에 DENIED 2건이 남는다. |

DB 대조 결과, 큰 목록의 길이와 `격리 HTTPS 합성 리허설 통과`가 나온다. HTTPX가 쿠키를 관리한다. 브라우저의 실제 SameSite 동작은 별도 확인한다. 같은 문서용 서브넷을 쓰는 리허설을 동시에 실행하지 않는다. 충돌 시 다른 네트워크를 지우거나 허용 대역을 넓히지 않고 시험을 중단한다.

## 요청과 데이터의 경계

- HSTS는 한 번의 로그인·접수 시험 중 HTTPS를 유지하고 임시 CA 교체 뒤 브라우저에 정책이 오래 남지 않도록 마지막 유효 응답부터 5분(`max-age=300`)으로 정했다. 범위를 시험 호스트 하나로 제한하고 `includeSubDomains`와 `preload`는 사용하지 않는다. 이 값은 합성 시험 전용이다. HTTPX는 응답 헤더를 검사하며 브라우저의 정책 저장·만료는 현장 확인 대상이다.
- [Caddy 2.11.9](https://github.com/caddyserver/caddy/releases/tag/v2.11.9) Alpine 이미지는 격리 시험에서 실제 인증서 발급·리다이렉트·TLS 종료와 전달 헤더 처리를 검증하기 위해 버전을 고정했다. 로컬 앱의 새 Python 의존성은 없다. [내부 CA](https://caddyserver.com/docs/caddyfile/directives/tls)만 사용하고 관리 API와 자동 신뢰 설치를 끈다. 공개 루트만 표준입력으로 시험 클라이언트에 전한다. CA 개인키와 DB는 각각 컨테이너의 tmpfs에 둔다.
- 세 네트워크 모두 internal이다. 합성 PC → `nexus.test`(Caddy) → 장부 → PostgreSQL 경로만 구성한다. 클라이언트는 앱·DB 망에, Caddy는 DB 망에 붙지 않는다. 장부의 DB 외 발신 차단을 유지한다. 호스트 방화벽과 외부 통신 차단의 현장 검증은 별도다.
- [Caddy](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy#defaults)는 클라이언트가 보낸 전달 헤더를 지우고 현재 연결로 다시 만든다. Uvicorn의 프록시 자동 처리를 끈다. 앱은 TCP 상대가 `198.51.100.2/32`인 경우에만 단일 IP를 받고, `192.0.2.16/28` 안의 허용 목록과 대조한다. 이 주소들은 격리 시험의 상한이다. 로컬 Docker·루프백 허용 목록을 가져오지 않는다.
- Host와 X-Forwarded-Host는 `nexus.test`, X-Forwarded-Proto는 `https`, Origin은 `https://nexus.test`로 한정한다. GET·HEAD만 Origin 생략을 허용한다. 세션 쿠키는 Secure·HttpOnly·SameSite=Strict다. 앱의 경계 검사는 로그인 전에 동작한다. 확인할 수 없는 주소는 TCP 상대만 기록한다. TLS나 SNI 단계에서 끝난 요청은 앱의 DENIED에 포함되지 않는다. 프록시 일반 로그와 Uvicorn 접근 로그에는 요청 경로·쿼리를 남기지 않는다.
- `config/security.yaml`의 `retention.live_data_enabled: false`는 승인 상태 표시다. 리허설은 이 값이 false가 아니면 시작을 거부한다. **이 값은 폼·파일의 실제 개인정보를 식별하거나 저장을 차단하지 않는다.** 별도 합성 DB, 임시 계정, 호스트 미게시와 합성 입력 절차를 함께 유지한다. 운영 DB 연결·실자료 입력은 금지한다.

## Windows 현장 확인과 복귀 (OPS 미실시)

1. 별도 승인된 Windows 시험 PC에서 Docker Desktop의 Linux 컨테이너와 로컬 엔진을 확인하고 위 명령을 실행한다. 합성 결과와 종료 상태를 기록한다. 호스트 신뢰 저장소·방화벽·운영 설정은 변경하지 않는다.
2. 추후 Q10과 별도 현장 시험망이 승인되면 담당자가 지정한 주소, 서버·프록시·업무 PC 대역과 공개 루트 지문을 독립적으로 대조한다. 이 리허설의 임시 루트를 설치하거나 개인키를 복사하지 않는다. 기존에 신뢰가 준비된 시험 브라우저에서 SAN·경고 없음·HTTP 전환·로그인·쿠키 속성·합성 저장을 확인한다. 경고를 우회하지 않는다.
3. 허용·비허용 PC 각각에서 접속해 브라우저 결과와 접속기록을 비교한다. NAT 때문에 두 PC가 게이트웨이 한 주소로 보이면 실패다. 게이트웨이를 허용하지 않는다. 승인된 시험 서버의 8000·5432·2019 직접 연결 차단과 방화벽, 절전·재부팅 후 복구도 확인한다. 현장 주소·식별 정보는 원내에만 남긴다.
4. 실패하면 입력을 중단한다. 스크립트는 성공·실패 시 이번 프로젝트만 종료하고 임시 저장소와 이미지 태그를 정리한다. 강제 종료 시 `docker compose ls -a`로 이번 실행의 정확한 `nexus-https-…` 이름을 확인한 뒤 아래처럼 해당 프로젝트만 정리한다. 기존 장부·볼륨은 건드리지 않는다. 기존 승인된 수기 절차를 유지하고 원인을 해결한 뒤 합성 시험부터 다시 한다.

```powershell
$project = Read-Host "이번 시험의 정확한 프로젝트 이름"
if ($project -cnotmatch '^nexus-https-[a-f0-9]{12}$') { throw "시험 프로젝트 이름 확인 필요" }
$empty = New-TemporaryFile
$previous = $env:REHEARSAL_PASSWORD
$oldApp = $env:CORIOPS_APP_PASSWORD
$oldBackup = $env:CORIOPS_BACKUP_PASSWORD
try {
    $env:REHEARSAL_PASSWORD = [guid]::NewGuid().ToString('N')
    $env:CORIOPS_APP_PASSWORD = [guid]::NewGuid().ToString('N')
    $env:CORIOPS_BACKUP_PASSWORD = [guid]::NewGuid().ToString('N')
    docker compose --env-file $empty.FullName -p $project -f docker-compose.https-test.yml down -v
} finally {
    $env:REHEARSAL_PASSWORD = $previous
    $env:CORIOPS_APP_PASSWORD = $oldApp
    $env:CORIOPS_BACKUP_PASSWORD = $oldBackup
    Remove-Item -LiteralPath $empty.FullName
}
```

이 시험은 법적 적합성이나 실사용 승인을 뜻하지 않는다. DB 준비 후 앱 전용 계정으로 실행한다. [권한 거부·감사 체크포인트](db-protection.md), 대조와 백업은 별도 검증한다.
