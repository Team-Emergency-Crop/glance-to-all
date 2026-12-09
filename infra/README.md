# Compose 실행과 서버 운영

Docker Compose 2.39 이상을 사용합니다. 명령은 모두 저장소 루트에서 실행합니다.
기본 Compose는 Web 정적 빌드+Caddy / Core / Vision / Qdrant 네 컨테이너이며 CPU로 실행됩니다.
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

Web HTML·VAD 자산·HTTP·WebSocket·Core→Vision gRPC·세션 정리를 확인합니다.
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
Core의 턴 기록(SQLite)은 `core-data` 볼륨의 `/data/turns.db`에 쌓입니다. `down -v`는 이 기록도 지우므로
서버에서는 쓰지 않습니다. 내보내기: `docker compose exec -T core python /app/scripts/export_turn_records.py > turns.jsonl`.

메인의 턴 기록 링크(`/team/turn-records`)에서 최신 기록을 열람하고 전체 JSONL을 내려받을 수 있습니다.
서비스 방문자는 로그인 없이 질문·답변 본문을 볼 수 있습니다.

### TTS 음성 저장(선택)

기본은 꺼짐이며 오디오를 저장하지 않습니다. `TTS_AUDIO_DIR=/data/tts`를 설정하면 Core가 Web으로 보낸 TTS 음성을
`core-data` 볼륨에 턴마다 WAV(24kHz mono PCM16) 하나로 저장합니다. 사용자 마이크 음성은 저장하지 않습니다.

- 켜기: 서버는 GitHub Variable `TTS_AUDIO_DIR`에 `/data/tts`를 등록하고 CD를 `check_only=false`로 실행합니다.
  로컬 Compose는 `apps/core/.env`에 설정하고 `docker compose up -d`로 갱신합니다.
- 끄기: GitHub Variable `TTS_AUDIO_DIR`을 삭제하거나 빈 값으로 바꾸고 CD를 `check_only=false`로 실행합니다.
  CD가 서버의 `apps/core/.env`에 빈 값을 반영하고 Core를 갱신하므로 서버에 직접 접속할 필요가 없습니다.
  저장을 꺼도 이미 저장된 WAV 파일은 삭제하지 않습니다. 로컬 Compose는 `.env` 값을 비우고 `docker compose up -d`로 갱신합니다.
- 파일 이름: `{UTC시각}_{session_id}_{turn_id}_{trigger}.wav`. 시각은 전송을 마치고 저장을 요청한 때입니다.
- 끼어들기·취소·오류로 중단된 턴은 서버가 보낸 분량까지만 저장합니다. 보낸 음성이 없으면 파일도 없습니다.
  Web에서 실제로 재생한 분량과는 다를 수 있습니다.
- 재생·가져오기: 웹의 턴 기록(`/team/turn-records`)에서 해당 턴의 재생 컨트롤로 듣거나 **WAV 다운로드**를 누릅니다.
  이미 저장된 파일도 세션·턴·유형이 일치하는 기록에 자동으로 연결됩니다. 파일이 없는 턴은 `저장된 음성 없음`으로 표시합니다.
  저장 옵션을 꺼도 DB 옆 `tts` 폴더(Compose: `/data/tts`)에 남은 파일은 계속 재생·다운로드할 수 있습니다.
  `TTS_AUDIO_DIR`에 다른 폴더를 설정했다면 그 폴더도 검색합니다. 사용자 지정 폴더의 파일은 옵션을 끄기 전에 DB 옆 `tts`로 옮겨야 계속 제공됩니다.
  서버에서 한꺼번에 꺼내려면 기존 `docker compose cp core:/data/tts ./tts`도 사용할 수 있습니다.
- 자동 삭제·용량 제한이 없으므로 필요한 기간만 켜고 오래된 파일은 직접 지웁니다. 저장에 실패하면 경고 로그만 남습니다.

### 프레임 저장(선택, 갤러리 보강용)

기본은 꺼짐입니다. `FRAME_SAVE_DIR=/data/frames`를 설정하면 Core가 받은 안경 프레임(JPEG)과 Vision 판정
(`frames.jsonl`: 판정·후보 점수·YOLO 박스)을 `core-data` 볼륨에 저장합니다. `FRAME_SAVE_MAX`장(기본 5000)을 넘으면 더 저장하지 않습니다.

- 켜기·끄기는 `TTS_AUDIO_DIR`와 같습니다(GitHub Variable `FRAME_SAVE_DIR` 등록·삭제 후 CD). Variable을 지우면 CD가 빈 값으로 꺼 줍니다.
- 관람객이 찍힐 수 있으므로 필요한 동안만 켜고, 서버 밖으로 옮기거나 커밋하지 않으며, 다 쓰면 `/data/frames`를 지웁니다.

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
서버 checkout을 해당 SHA의 detached HEAD로 고정합니다.

GitHub Variables에는 `DEPLOY_HOST`, `DEPLOY_PORT`, `DEPLOY_USER`, `DEPLOY_SCRIPT`를 설정합니다.
`DEPLOY_SCRIPT`는 서버 checkout의 `infra/receive-deploy.sh` 절대 경로입니다.
Secrets에는 CD 전용 `DEPLOY_SSH_KEY`와 신뢰된 서버 host key인 `DEPLOY_KNOWN_HOSTS`를 설정합니다.

앱 설정은 `apps/core/.env.example`, `apps/vision/.env.example`의 변수명을 기준으로 자동 전달합니다.
같은 이름의 변수를 예제에 추가하면 다음 CD부터 전달 대상이 됩니다.

- `*_API_KEY`, `*_API_KEYS`는 같은 이름의 GitHub Actions Secrets에 등록합니다.
  `GEMINI_API_KEYS`, `GEMINI_API_KEY`, `RAG_EMBEDDING_API_KEY`, `RAG_LLM_API_KEY`,
  `RAG_DECISION_API_KEY`, `RAG_RERANKER_API_KEY`, `RAG_QDRANT_API_KEY`가 해당합니다.
- 일반 설정은 같은 이름의 GitHub Actions Variables가 우선하며, 미등록이면 예제의 비어 있지 않은 기본값을 사용합니다.
  모델명·검색 정책·타임아웃·작품 확정 기준 등을 이 방식으로 변경할 수 있습니다.
  `RAG_QDRANT_URL` 기본값은 `http://qdrant:6333`입니다.
- 비어 있는 선택 설정과 미등록 Secret은 기존 서버 값을 유지합니다. 기존 키를 삭제하려면 서버 환경 파일에서도 삭제합니다.
  `GEMINI_STT_LANGUAGE`처럼 빈 값이 의미 있는 설정은 빈 Variable을 명시하면 빈 값으로 반영합니다.
  예외로 `TTS_AUDIO_DIR`은 Variable이 없으면 빈 값으로 반영하여 TTS 음성 저장을 끕니다.
- `CORE_HOST`, `CORE_PORT`, `VISION_ADDRESS`, `VISION_HOST`, `VISION_PORT`는 Compose가 관리합니다.
  루트 `.env`의 공개 포트·모델 마운트 등 서버 인프라 설정은 서버에서 관리합니다.
- Vision 모델 경로는 주석 처리된 예제 변수도 Variables로 지정할 수 있습니다. 컨테이너 내부 경로를 사용합니다.

음성 키는 `GEMINI_API_KEYS`에 `key1,key2`처럼 등록하거나 `GEMINI_API_KEY`를 사용합니다.
키 앞뒤의 공백은 정리하며, 설정을 한 줄의 인코딩된 데이터로 SSH 표준 입력에 전송합니다.
서버는 배포 잠금 안에서 앱별 `.env`를 권한 `600`으로 교체합니다.
설정값은 로그·원격 명령 인자로 출력하지 않습니다. 접속 검사에서는 앱 설정을 전달하지 않습니다.
Secret 또는 Variable 변경 후에는 CD를 `check_only=false`로 수동 실행합니다.

Qdrant는 기본 서비스이므로 별도 프로필 없이 함께 시작합니다. `infra/deploy.sh`의 `--profile rag`는 남아 있지만 현재 Qdrant 서비스에는 프로필 조건이 없습니다.
Qdrant 데이터는 저장소의 `./data/qdrant`를 컨테이너 `/qdrant/storage`에 bind mount해 보관합니다.
백업은 Qdrant 스냅샷 또는 서비스를 중지한 뒤 해당 호스트 폴더를 복사하는 방식으로 수행합니다.
`down -v`는 이 bind mount 폴더를 삭제하지 않지만 `core-data` 등 named volume은 삭제하므로 서버에서는 사용하지 않습니다.
`RAG_QDRANT_API_KEY`는 외부의 인증된 Qdrant에 접속할 때 쓰는 클라이언트 키이며, 내부 Qdrant의 인증 설정은 별도로 구성해야 합니다.

서버 첫 배포 확인 후에만 `DEPLOY_ENABLED=true`로 자동 배포를 활성화합니다.

Actions의 CD 수동 실행은 `check_only=true`가 기본이며 SSH 접속과 Docker 상태만 확인합니다.
`check_only=false`는 해당 main SHA의 CI 성공을 확인한 후 실제 소스를 전송합니다.
문서만 바뀌어 CI가 생략된 SHA를 수동 배포하려면 먼저 Actions에서 해당 main의 CI를 수동 실행합니다.
접속 검사 성공은 Docker/GPU/HTTPS 또는 실제 배포 완료를 의미하지 않습니다.
문제가 생기면 서버에서 이전 성공 SHA를 checkout하고 같은 배포 명령을 실행합니다.

## 학습 계정의 모델을 배포에서 사용

비전 담당자는 `gta_training`에만 접속합니다. 다음 고정 경로에 export 폴더를 복사하거나
그 폴더를 가리키는 심볼릭 링크를 두면, 다음 CD가 자동으로 가져와 배포합니다.
담당자가 게시 스크립트를 실행하거나 `gta_deploy`에 접속할 필요는 없습니다.

```text
/home/gta_training/deploy-models/vision/
├── detection/   # artifact_det.onnx, manifest.json
└── embedding/   # embed.onnx, gallery.npy, gallery.json, manifest.json
```

학습 계정에서 링크로 모델을 선택하는 예시입니다. `ln -sfnT`는 기존 경로가 심볼릭 링크인
경우 교체합니다. 실제 디렉터리를 지우거나 덮어쓰지는 않으므로, 복사 방식과 링크 방식 중 하나로 관리합니다.
학습 중인 폴더 대신 export가 완료된 폴더를 선택하고, 두 모델 선택을 마친 뒤 CD를 실행합니다.

```bash
ln -sfnT ~/data/s2/models/<검출-export-폴더> ~/deploy-models/vision/detection
ln -sfnT ~/data/vision-db/models/<임베딩-export-폴더> ~/deploy-models/vision/embedding
```

한 모델만 바꿀 때는 해당 링크만 교체합니다. 원본 폴더 이름이 바뀌어도 앱 config 경로를 수정하지 않습니다.
게시본의 배치 경로는 배포할 코드의 YAML에서 읽고, 실제 모델명은 manifest에서 읽습니다.
검출 ONNX 파일명은 YAML의 파일명과 같아야 합니다. manifest의 해시도 새 파일과 일치해야 합니다.
임베딩 모델·DB를 바꿨다면 임계값·작품 매핑 등의 앱 설정과 호환성도 비전 담당자가 확인합니다.

모델만 변경한 경우 Git 커밋 없이 GitHub Actions → **CD → Run workflow → main → check_only=false**로 실행합니다.
`check_only=true`는 접속 검사만 하며 모델 게시나 배포를 하지 않습니다.
선택한 main SHA의 성공한 CI 기록이 필요하며, 기록이 없으면 먼저 같은 main에서 CI를 실행합니다.
코드나 앱 설정을 함께 변경했다면 모델 경로를 준비한 뒤 PR을 병합하면 CI 성공 후 CD가 자동 실행됩니다.

CD는 학습 계정의 고정 입력 경로를 각 한 번 해석하고, 두 모델을 별도 릴리스로 복사합니다.
SHA256·gallery 행 수를 검사하며, 내용이 같으면 기존 릴리스를 재사용합니다.
입력 폴더나 링크가 이후 바뀌어도 실행 중인 서비스는 기존 릴리스를 계속 사용합니다.
그다음 실제 컨테이너에서 모델을 로드해 검사하고 운영 Vision을 갱신합니다.
불완전한 파일이나 호환되지 않는 모델은 운영 컨테이너를 교체하기 전에 배포를 실패시킵니다.
이후 health/smoke 실패에 대한 자동 롤백은 없습니다.

성공한 모델 경로는 배포 계정의 저장소 `.runtime/last-successful-vision-models`에 기록합니다.
이전 릴리스는 `~/shared/vision-models/releases/`에 보존하며, 같은 모델을 다시 CD하면 Vision을 불필요하게 재시작하지 않습니다.

### 최초 서버 연결과 권한

학습 계정에는 저장소의 `infra/publish-vision-models.py`를 `~/bin/publish-vision-models.py`에 설치합니다.
배포 계정은 Python 3·PyYAML, 학습 계정은 Python 3·`setfacl`이 필요합니다.
배포 계정의 전용 SSH 키는 학습 계정 `authorized_keys`에 다음 제한으로 등록합니다.
기존 로그인 키는 유지합니다. 아래 공개키 자리에는 생성한 전용 키의 `.pub` 내용을 넣습니다.

```text
from="127.0.0.1",restrict,command="/usr/bin/python3 /home/gta_training/bin/publish-vision-models.py --request" ssh-ed25519 <전용-공개키>
```

이 키는 서버 내부에서 모델 스냅샷 명령만 실행합니다. 일반 셸·포트 전달은 허용하지 않습니다.
서버 host key는 기존의 신뢰된 SSH 연결을 통해 확인해 별도 known_hosts 파일에 저장합니다.
학습 원본 `~/data`는 배포 계정의 직접 접근을 차단하고, 만들어진 공유 릴리스만 ACL로 읽도록 허용합니다.
컨테이너에는 학습 계정의 GID를 추가하고 모델 폴더를 읽기 전용으로 연결합니다.

배포 계정의 `infra/server.env`에 자동 가져오기를 활성화합니다.

```bash
VISION_MODELS_PUBLISH_TARGET=gta_training@127.0.0.1
VISION_MODELS_PUBLISH_PORT=22
VISION_MODELS_PUBLISH_KEY=/home/gta_deploy/.ssh/vision-model-publish
VISION_MODELS_PUBLISH_KNOWN_HOSTS=/home/gta_deploy/.ssh/vision-model-known-hosts
```

배포 계정의 저장소 루트 `.env`는 기존 모델 마운트 설정을 유지합니다.

```dotenv
COMPOSE_FILE=compose.yaml:compose.models.yaml
VISION_MODELS_HOST_PATH=/home/gta_training/shared/vision-models/current
VISION_MODELS_GID=1028
```

운영 CD에서는 가져온 실제 릴리스 경로가 위 기본 `current` 경로보다 우선합니다.
추가 Compose healthcheck는 `glance.v1.VisionService`의 모델 로딩 완료를 검사합니다.
기본 Compose만 사용하는 로컬·CI 실행에는 학습 계정 연결이나 모델 파일이 필요하지 않습니다.

롤백은 배포 계정에서 자동 가져오기를 이번 실행에만 생략하고 이전 릴리스 경로를 지정합니다.

```bash
VISION_MODELS_SKIP_SYNC=1 \
VISION_MODELS_HOST_PATH=/home/gta_training/shared/vision-models/releases/<이전-버전> \
  flock -n .runtime/deploy.lock bash infra/deploy.sh
```

다음 일반 CD는 다시 고정 입력 경로에서 모델을 가져옵니다. 롤백을 유지하려면 비전 담당자가
입력 링크를 이전 모델로 돌려둡니다. 현재 사용 중이거나 롤백할 릴리스는 삭제하지 않습니다.

Core의 `/api/vision/status`는 실제 gRPC 전송 상태를 조회하지만 `recognition_ready=false`와 `mode=scaffold`는 고정값입니다. `/api/ready`도 503을 고정 반환합니다.
이 배포의 모델 준비 여부는 Vision gRPC health로 판정합니다. GPU 접근·인식 정확도 검증은 별도입니다.
