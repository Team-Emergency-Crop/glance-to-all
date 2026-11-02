# Compose 실행과 서버 운영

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
캐시된 빌드의 이미지 식별자를 유지하려고 빌드는 `--provenance=false`를 사용합니다. 빌드 메타데이터의
시간만 바뀌어 변경 없는 컨테이너까지 재시작하는 일을 막습니다. Compose 파일의 `provenance: false`가
무시되는 [Docker Compose 버그](https://github.com/docker/compose/issues/14111)도 있어 CLI 옵션을 명시합니다.

## 서버 운영

포트·도메인·nginx 라우팅·계정명·인증서 파일 경로와 운영 스크립트는 이 디렉터리에서 버전 관리합니다.
개인키·인증서 개인키·비밀번호·API 토큰은 포함하지 않습니다. 실제 서버 환경 파일 `infra/server.env`와
`infra/*.pem`, `infra/*.key`는 Git과 Docker 빌드에서 제외합니다.
팀원과 제출물 검토자는 앞의 공통 Compose 명령으로 서버 계정 없이 실행할 수 있습니다.

현재 서버의 공개 주소는 `https://gta.cspc.me`입니다. 기존 nginx가 HTTPS를 처리하고
`127.0.0.1:8080`의 Web으로 전달합니다. Core·Vision 포트는 외부에 공개하지 않습니다.
Compose의 localhost 바인딩과 `SITE_ADDRESS=:80`은 유지합니다.
2026-10-26 첫 서버 배포와 공개 HTTPS/WS 연결을 확인했으며 자동 CD를 활성화했습니다.

최초 서버 설정:

```bash
cp infra/server.env.example infra/server.env
sudo bash infra/setup-server.sh
```

실제 앱 경로·공개 URL은 `infra/server.env`에서 설정합니다.
`setup-server.sh`는 GTA 전용 nginx site·인증서·갱신 hook을 설정하고 `gta_deploy`를 docker 그룹에 추가합니다.
기존 nginx site/인증서는 유지하며 Docker daemon을 재시작하지 않습니다.
nginx 검사 또는 인증서 발급 실패 시 이 스크립트가 변경한 site 설정을 복원합니다.
sudo 비밀번호는 사용자의 터미널에서 입력하며 저장하지 않습니다. Docker 그룹 반영에는 SSH 재접속이 필요합니다.

## 배포와 CD

```bash
bash infra/deploy.sh
```

현재의 깨끗한 checkout을 빌드하고 Compose health와 Web/HTTP/WebSocket/gRPC smoke를 검사합니다.
로컬 smoke는 기본 `http://web`, 서버에서는 `infra/server.env`의 공개 HTTPS 주소를 사용합니다.
실행/검사 실패 시 실패로 종료하며 자동 롤백은 하지 않습니다. 배포 시 Core의 메모리 세션은 초기화될 수 있습니다.
성공 SHA는 `.runtime/last-successful-deploy`에 기록합니다.

CD는 CI에 성공한 main의 정확한 SHA를 Git bundle로 전송하고 서버의 `infra/receive-deploy.sh`를 호출합니다.
서버에는 GitHub 접근 토큰이 필요하지 않습니다. 동시 배포와 진행 중인 배포 취소를 막고,
서버 checkout을 해당 SHA의 detached HEAD로 고정합니다. 기존 `.env`·모델·볼륨은 보존합니다.

GitHub Variables에는 `DEPLOY_HOST`, `DEPLOY_PORT`, `DEPLOY_USER`, `DEPLOY_SCRIPT`를 설정합니다.
`DEPLOY_SCRIPT`는 서버 checkout의 `infra/receive-deploy.sh` 절대 경로입니다.
Secrets에는 CD 전용 `DEPLOY_SSH_KEY`와 신뢰된 서버 host key인 `DEPLOY_KNOWN_HOSTS`를 설정합니다.
서버 첫 배포 확인 후에만 `DEPLOY_ENABLED=true`로 자동 배포를 활성화합니다.

Actions의 CD 수동 실행은 `check_only=true`가 기본이며 SSH 접속과 Docker 상태만 확인합니다.
`check_only=false`는 해당 main SHA의 CI 성공을 확인한 후 실제 소스를 전송합니다.
문서만 바뀌어 CI가 생략된 SHA를 수동 배포하려면 먼저 Actions에서 해당 main의 CI를 수동 실행합니다.
접속 검사 성공은 Docker/GPU/HTTPS 또는 실제 배포 완료를 의미하지 않습니다.
문제가 생기면 서버에서 이전 성공 SHA를 checkout하고 같은 배포 명령을 실행합니다.

## 학습 계정의 모델을 배포에서 사용

같은 Linux 서버의 `gta_training`이 모델을 게시하고 `gta_deploy`가 읽습니다.
관리자 권한 없이 ACL로 공유하며, 학습 계정 홈에는 탐색(`x`)만 허용합니다.
학습 원본인 `~/data`는 배포 계정의 접근을 명시적으로 차단합니다.
서버에는 Python 3와 `setfacl`이 필요합니다.

학습 계정에서 실행합니다. 최초에는 저장소의 `infra/publish-vision-models.py`를
`~/bin/publish-vision-models.py`에 복사해 둡니다.

```bash
python3 ~/bin/publish-vision-models.py
```

기본 입력은 다음 두 폴더입니다. 다른 export를 게시할 때는 두 경로를 순서대로 인자로 넘깁니다.
폴더 이름과 모델 파일 이름은 앱 YAML이 가리키는 경로와 일치해야 합니다.

- `~/data/s2/models/v1_sample480_yolo26n/`: `artifact_det.onnx`, `manifest.json`
- `~/data/vision-db/models/dinov2_vits14_cls_api-site/`: `embed.onnx`, `gallery.npy`, `gallery.json`, `manifest.json`

원본은 보존합니다. 두 모델과 manifest·gallery를 `~/shared/vision-models/releases/<version>/`에
복사하고 SHA256과 gallery 행 수를 검사한 뒤 `current` 심볼릭 링크를 원자적으로 교체합니다.
배포 계정은 게시본만 읽을 수 있고 쓰기는 학습 계정만 할 수 있습니다.
이전 게시본은 유지하므로 실행 중인 컨테이너가 새 파일과 이전 파일을 섞어 읽지 않습니다.
gallery JSON은 manifest에 해시가 없어 행 수만 검사하며, 실제 gallery 배열 규격은 배포 전 앱 로딩으로 검사합니다.

배포 계정의 저장소 루트 `.env`에 설정합니다. GID는 게시 스크립트 출력 또는
`ssh gta_training id -g`로 확인하며, 현재 서버에서는 `1028`입니다.

```dotenv
COMPOSE_FILE=compose.yaml:compose.models.yaml
VISION_MODELS_HOST_PATH=/home/gta_training/shared/vision-models/current
VISION_MODELS_GID=1028
```

추가 Compose 설정은 모델을 `/app/data/artifacts/vision`에 읽기 전용으로 연결하고,
컨테이너 사용자(`10001:10001`)에 학습 계정의 숫자 GID를 보조 그룹으로 추가합니다.
기존 YAML의 `../../data/artifacts/vision/...` 경로를 그대로 사용하므로 앱 config 변경은 필요 없습니다.
로컬과 CI의 모델 없는 실행은 기본 Compose만 사용합니다.

게시 후 배포 계정에서 기존 `bash infra/deploy.sh`를 실행하거나 CD를 실행합니다.
코드 변경 없이 모델만 게시한 경우도 배포 명령을 실행해야 합니다. 자동으로 학습 결과를 활성화하지 않습니다.
배포는 `current`를 실제 릴리스 경로로 한 번 해석해 고정하고, 별도 컨테이너에서 모델을 로드해
검증한 뒤 서비스를 갱신합니다. 릴리스 경로가 바뀌면 Vision이 재생성되고, 같은 릴리스는 불필요하게 재시작하지 않습니다.
추가 Compose healthcheck는 전송 생존 대신 `glance.v1.VisionService`의 모델 로딩 완료를 확인합니다.
성공한 릴리스 경로는 `.runtime/last-successful-vision-models`에 기록합니다.

롤백은 배포 계정 `.env`의 `VISION_MODELS_HOST_PATH`를 이전 `releases/<version>` 절대 경로로
설정한 뒤 같은 배포 명령을 실행합니다. 현재 사용 중이거나 롤백할 릴리스는 삭제하지 않습니다.

Core의 `/api/vision/status`와 `/api/ready`는 아직 scaffold 상태를 고정 반환합니다.
이 배포의 모델 준비 여부는 Vision gRPC health로 판정합니다. GPU 접근·인식 정확도 검증은 별도입니다.
