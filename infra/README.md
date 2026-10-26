# Compose 실행과 서버 전환

Docker Compose 2.39 이상을 사용합니다. 명령은 모두 저장소 루트에서 실행합니다.
기본 Compose는 Web 정적 빌드+Caddy / Core / Vision 세 컨테이너이며 CPU로 실행됩니다.
Python 실행 관리자 대신 Compose가 시작·종료·로그·health·의존 순서를 관리합니다.

## 로컬 실행

```bash
docker compose build --provenance=false
docker compose up -d --wait
docker compose logs -f
docker compose down
```

Web은 http://localhost:8080 입니다. Core·Vision은 Compose 내부 네트워크에서만 접근합니다.
기본 설정에는 API 키가 필요하지 않습니다. 모델이 연결되지 않은 Vision은 전송 health만 정상이며,
인식 501과 `/api/ready` 503은 현재 의도된 응답입니다.

연결 검사:

```bash
docker compose exec -T -e SMOKE_BASE_URL=http://web -e SMOKE_CHECK_WEB=1 core python /app/scripts/smoke.py
```

세 HTML 페이지·VAD 자산·HTTP·WebSocket·Core→Vision gRPC·세션 정리를 확인합니다.
이 검사는 실제 모델 추론·음성 API·브라우저 권한·GPU 성능을 검증하지 않습니다.

## 수정하며 개발

기본 실행이 켜져 있다면 먼저 종료하고 개발용 설정으로 실행합니다.

```bash
docker compose down
docker compose -f compose.yaml -f compose.dev.yaml up --build --watch
```

- Web: 소스/HTML을 bind mount하고 Vite HMR을 사용합니다.
- Core: 소스/계약을 bind mount하고 uvicorn reload를 사용합니다.
- Vision: 소스/계약을 bind mount하고 Compose Watch가 변경 시 재시작합니다.
- 의존성·Dockerfile을 바꾸면 명령을 종료하고 위 명령으로 다시 빌드합니다.
- 개발 설정을 쓴 동안 `exec`·`logs`·`down`에도 같은 `-f compose.yaml -f compose.dev.yaml`을 사용합니다.
- Core 재시작 시 메모리 세션이 사라지므로 브라우저에서 다시 연결합니다. Core는 1 worker를 유지합니다.

호스트에서 특정 파트만 작업하는 방식도 가능합니다. `uv sync --directory apps/core --locked`,
`uv sync --directory apps/vision --locked`, `npm --prefix apps/web ci`로 해당 환경을 준비합니다.
기존 Python bootstrap/dev 스크립트는 제거했으며 계약 생성과 smoke는 Python 도구로 유지합니다.

## 환경 변수와 비밀값

루트 `.env`는 Compose 치환용이며 생략할 수 있습니다. 포트가 충돌하면 다른 포트를 지정합니다.

```bash
WEB_PORT=18080 WEB_TLS_PORT=18443 docker compose up -d --wait
```

지속적으로 설정하려면 루트 `.env.example`을 `.env`로 복사해 수정합니다.
Core API 키는 `apps/core/.env.example`을 `apps/core/.env`로 복사해 설정합니다.
Vision 설정은 필요할 때 `apps/vision/.env`에 둡니다. 두 앱의 `.env`는 Compose가 선택적으로 로드합니다.
호스트에서 앱을 직접 실행할 때는 기존처럼 환경 변수를 별도로 주입합니다.

Core의 `VISION_ADDRESS=vision:50051`, Vision의 `VISION_HOST=0.0.0.0`은 Compose가 지정합니다.
컨테이너 사이에서는 `127.0.0.1`로 다른 서비스를 호출할 수 없습니다.
설정값 변경 후에는 `up -d`로 컨테이너를 갱신합니다. `.env`·가중치·로컬 가상환경은 빌드에서 제외합니다.

VAD의 ONNX/WASM 자산은 설치된 npm 패키지에서 빌드 시 복사합니다. Git에 추가하지 않습니다.
Caddy 인증서와 상태는 named volume에 보관합니다. 일반 `down`은 이 데이터를 유지합니다.
서버 한 대에서 직접 빌드하므로 배포 빌드는 `--provenance=false`를 사용합니다. 빌드 메타데이터의
시간만 바뀌어 변경 없는 컨테이너까지 재시작하는 일을 막습니다. Compose 파일의 `provenance: false`가
무시되는 [Docker Compose 버그](https://github.com/docker/compose/issues/14111)도 있어 CLI 옵션을 명시합니다.

## GTA 서버 초기 설정

- SSH: `gta_deploy@cspc.me:10022` (로컬 별칭 `gta_deploy`).
- 저장소: `/home/gta_deploy/apps/glance-to-all`.
- 공개 주소: `https://gta.cspc.me`.
- 기존 nginx가 HTTPS를 처리하고 `127.0.0.1:8080`의 Web으로 전달합니다.
  Compose의 localhost 바인딩과 `SITE_ADDRESS=:80`은 유지합니다.

서버에서 sudo가 필요한 최초 설정:

```bash
sudo bash /home/gta_deploy/apps/glance-to-all/infra/setup-server.sh
```

이 스크립트는 GTA 전용 nginx site를 추가하고 기존 Certbot 계정으로 GTA 전용 인증서를 발급합니다.
HTTP 인증 경로와 해당 인증서의 갱신 후 nginx reload hook을 구성하고 계정을 docker 그룹에 추가합니다.
기존 site·인증서는 변경하지 않으며 Docker daemon을 재시작하지 않습니다.
nginx 설정 검사 또는 인증서 발급 실패 시 이 스크립트가 변경한 site 설정을 복원합니다.
그룹 반영에는 SSH 재접속이 필요합니다. sudo 비밀번호는 GitHub에 저장하지 않습니다.

Vision의 CUDA 베이스 이미지·모델 의존성·GPU 장치 설정은 실제 GPU 컨테이너 동작 확인 후 추가합니다.
현재 Vision은 CPU scaffold이며 GPU 모델 완료를 뜻하지 않습니다.
가중치·이미지 색인·RAG 데이터는 서버 디렉터리/볼륨에 두며 코드 배포 때 다운로드·재색인하지 않습니다.
Qdrant가 필요해질 때 영속 볼륨을 포함해 서비스 하나를 추가합니다.

## 배포 명령과 SSH CD

```bash
./infra/deploy.sh
```

서버에서는 `SMOKE_BASE_URL=https://gta.cspc.me ./infra/deploy.sh`로 실행해
인증서 검증을 포함한 공개 주소를 검사합니다. 로컬 기본값은 `http://web`입니다.

현재 checkout을 빌드한 뒤 서비스 갱신·health 대기·Web 경유 smoke를 순서대로 수행합니다.
빌드 실패 시 실행 중인 서비스를 교체하지 않습니다. 실행/검사 실패 시 종료 코드로 실패를 보고하며 자동 복구는 하지 않습니다.
성공한 커밋은 `.runtime/last-successful-deploy`에 기록합니다. 커밋된 깨끗한 checkout에서 사용합니다.
배포 중 짧은 중단과 Core 세션 초기화를 허용합니다.

CD workflow는 CI에 성공한 main push의 정확한 SHA를 checkout하고 Git bundle을 SSH로 전송합니다.
서버에는 GitHub 접근용 토큰/키가 필요하지 않습니다. 서버 checkout은 배포 SHA에 detached 상태로 고정하며,
기존 `.env`·모델·볼륨은 유지합니다. nginx는 배포마다 수정하지 않습니다.
공개 HTTPS 주소를 통해 HTML/VAD 자산·HTTP·WebSocket·gRPC smoke를 수행합니다.
배포는 동시에 하나만 실행하고 진행 중인 배포를 취소하지 않습니다. 더 최신 main이 있으면 오래된 자동 배포는 생략합니다.

GitHub repository 설정:

| 종류 | 이름 | 값 / 용도 |
| --- | --- | --- |
| Variable | `DEPLOY_HOST` | `cspc.me` |
| Variable | `DEPLOY_PORT` | `10022` |
| Variable | `DEPLOY_USER` | `gta_deploy` |
| Variable | `DEPLOY_PATH` | `/home/gta_deploy/apps/glance-to-all` |
| Variable | `DEPLOY_URL` | `https://gta.cspc.me` |
| Variable | `DEPLOY_ENABLED` | 최초에는 `false`, 서버 첫 배포 검증 후 `true` |
| Secret | `DEPLOY_SSH_KEY` | CD 전용 개인키. 개인 SSH 키와 분리 |
| Secret | `DEPLOY_KNOWN_HOSTS` | 기존 신뢰된 SSH 연결로 확인한 서버 host key |

Actions의 **CD → Run workflow → check_only=true**는 SSH 접속과 Docker 상태만 확인합니다.
Docker 권한이 없어도 SSH 확인은 성공할 수 있으며 배포 완료를 의미하지 않습니다.
`check_only=false`는 해당 main SHA의 CI 성공을 확인한 후 실제 배포합니다.
최초 수동 배포와 공개 HTTPS/WS 검증이 통과한 다음 `DEPLOY_ENABLED=true`로 자동 배포를 켭니다.
문제가 생기면 서버에서 이전 성공 SHA를 checkout하고 같은 배포 명령을 실행합니다.
