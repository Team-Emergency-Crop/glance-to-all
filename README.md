# Glance-To-All

Glance-To-All(GTA)은 **Rokid 스마트 글라스용 AI 도슨트**입니다. 최종 설계에서 글라스의
AIUI Agent는 IMU 주시 판정·카메라·안경테 탭과 STT, 수신 WAV 재생을 맡습니다.
서버는 작품 인식과 세션 문맥, 작품별 사전 해설과 근거 기반 답변, TTS 음성 합성을 제공합니다.

- [최종 아키텍처와 구현 상태](docs/architecture.md)
- [Glasses](apps/glasses/) · Rokid AIUI Agent와 Core 연결
- [Core](apps/core/) · 세션과 턴, Vision 호출, 해설·질문 처리
- [Vision](apps/vision/) · YOLO 작품 영역 검출과 DINOv2 유사도 비교
- [Web](apps/web/) · 브라우저 관람 및 개발 실험실

## 팀 협업 / AI agent 시작점

모든 팀원과 AI agent는 [AGENTS.md](AGENTS.md)를 먼저 읽고
[5인 팀 Git workflow](docs/git-workflow.md)에 따라 작업합니다.
GitHub Free에서 작업 브랜치 → PR → Squash merge로 운영합니다.
리뷰는 공통 영역·계약 변경 시 권장하며 필수 병합 조건은 아닙니다.
자동으로 AGENTS.md를 읽지 않는 도구에는 workflow 문서의 시작 지시문을 전달하세요.

## 서버·Web 개발 환경 실행

필요 도구: Docker와 Docker Compose 2.39 이상. macOS/Windows는 Docker Desktop을 실행합니다.
호스트에 Python·uv·Node를 설치하지 않아도 Compose 서비스를 실행할 수 있습니다.

```bash
docker compose build --provenance=false
docker compose up -d --wait
```

Web 정적 빌드+Caddy, Core, Vision, Qdrant를 실행합니다. 최초 빌드는 이미지·의존성을 내려받습니다.
기본 실행에는 `.env`·API 키·GPU가 필요하지 않습니다.

- Web: http://localhost:8080
- 참가자용 전시품 채팅: http://localhost:8080/docent — 네 작품 중 하나를 선택해 Core 도슨트와 대화합니다.
  작품 사진과 제목 아래의 사전 해설은 생성 키 없이 볼 수 있습니다. 질문에는 같은 작품의 해설과 최근 대화(최대 8개 메시지)가 전달됩니다.
  작품을 오가면 해당 작품의 대화를 이어갑니다. **전체 대화 초기화**를 누르면 이 탭의 모든 작품 연결과 대화가 정리되고 선택한 작품의 해설부터 다시 시작합니다.
- 실시간 지연 시간: http://localhost:8080/live — 가장 최근 음성 턴의 작품·해설·서버 측정값을 보여 줍니다. 음성은 **소리 켜기**를 누른 뒤 새로 도착한 조각부터 재생합니다.
- 관람 실험실: http://localhost:8080/visit_lab
- 음성 실험실: http://localhost:8080/audio_lab
- Vision·카메라 실험실: http://localhost:8080/vision_lab
<!-- RAG 실험실 안내 시작 -->
- RAG 실험실: http://localhost:8080/rag_lab — 작품 자료·검색·프롬프트·답변 확인.
  Qdrant는 기본 서비스에 포함되어 일반 `docker compose up -d --wait`로 함께 실행됩니다.
  API 설정·기록 다운로드·개발 실행은 [RAG 실험실 안내](apps/core/src/glance_core/rag/lab/README.md)를 참고하세요.
<!-- RAG 실험실 안내 끝 -->
- Core HTTP·WebSocket은 Web의 `/api`·`/ws`로 접근하며 Core·Vision 포트는 외부에 공개하지 않습니다.

로그 확인과 종료:

```bash
docker compose logs -f
docker compose down
```

코드를 수정하며 개발할 때는 개발용 설정을 함께 사용합니다. Web은 Vite HMR, Core는 자동 reload,
Vision은 Compose Watch로 재시작합니다. 기존 실행이 있다면 먼저 `docker compose down`합니다.

```bash
docker compose -f compose.yaml -f compose.dev.yaml up --build --watch
```

접속 주소는 같습니다. 의존성 변경 후에는 위 명령으로 다시 빌드합니다.
설정·API 키·포트 변경과 컨테이너 단위 작업은 [infra/README.md](infra/README.md)를 참고하세요.
기본 공개 범위는 localhost입니다. 휴대폰 실증에는 신뢰되는 HTTPS/WSS와 별도 접속 경로가 필요합니다.

## 확인

실행 중인 환경에서:

```bash
docker compose exec -T -e SMOKE_BASE_URL=http://web -e SMOKE_CHECK_WEB=1 core python /app/scripts/smoke.py
```

Web HTML·VAD 자산과 실제 HTTP/WebSocket/gRPC 연결을 확인합니다.
Vision 모델 파일(`data/artifacts/vision`, Git 제외)이 없는 환경에서는 인식 요청이 HTTP 501 / gRPC UNIMPLEMENTED로 응답하는 것이 정상입니다.
`/api/health`는 Core 생존 확인, `/api/vision/status`는 gRPC 전송 확인입니다.
`/api/ready`는 아직 준비 상태를 통합하지 않아 503을 반환합니다. Compose는 생존/전송 health만 검사합니다.

CI는 PR/main 변경 시 기존 Web·Core 테스트, Web 빌드, Vision import, 연결 검사, 계약 재생성 차이와
Compose 설정을 확인합니다. 문서만 바뀌면 생략하고, GPU·실제 외부 API·컨테이너 빌드는 실행하지 않습니다.
CD workflow는 CI에 성공한 main 소스를 서버의 `infra/receive-deploy.sh`로 전달합니다.
배포·nginx·초기 설정은 `infra/`에서 관리하고, 접속 정보·키는 GitHub 설정에 둡니다.
필수 리뷰·병합 보호 규칙은 추가하지 않습니다.

## 구조와 파트별 작업 위치

```text
apps/glasses/             Rokid AIUI Agent
apps/web/                 Web UI, capture, vad, playback
apps/core/                api, orchestration, voice, rag, clients
apps/vision/              gRPC, pipeline, detection, identification
contracts/proto/          공통 wire 계약 정본
contracts/python/         생성된 메시지·gRPC 패키지
contracts/client-events/  Core WebSocket 계약 요약
tools/contracts/          코드 생성 도구의 독립 환경
pipelines/                색인 구축·검출 모델 학습
experiments/              모델·RAG 비교 실험
data/manifests/           작은 카탈로그·산출물 버전 메타데이터
infra/                    Caddy·nginx·배포·서버 초기 설정
compose.yaml              Web/Core/Vision 기본 실행
compose.dev.yaml          HMR·reload·Vision Watch 개발 설정
scripts/                  계약 생성·연결 검사
docs/                     아키텍처·협업·검증 기록
```

Core와 Vision은 각각 pyproject.toml·uv.lock·.venv를 사용합니다. 루트 uv workspace는 없습니다.
Core 내부 Voice·RAG는 Core의 환경을 공유하고 함수로 연결합니다.
환경별 추가 의존성 예시:

```bash
uv add --directory apps/core <package>
uv add --directory apps/vision <package>
npm --prefix apps/web install <package>
```

상태·턴·취소는 Core가 소유하고, Vision 판별 구현은 `identification/interface.py` 뒤에서 교체합니다.
의존성·계약 변경은 영향받는 부분을 확인하고, 필요한 영향·검증 결과만 PR에 짧게 남깁니다.

## 계약 재생성

```bash
uv run --directory tools/contracts --locked python ../../scripts/generate_contracts.py
```

이 명령에는 호스트의 uv가 필요합니다. 생성 코드는 저장소에 포함하여 컨테이너 실행 시 생성기를 요구하지 않게 합니다.
수정은 .proto에서 하고 재생성합니다. 도구와 런타임의 버전을 함께 확인하세요.

## 기준 문서

- [Notion 개발 아키텍처](https://app.notion.com/p/Glance-To-All-3f79bf34cd2980df8328d686082e9cbf)
- [전체 아키텍처와 개발 경계](docs/architecture.md)
- [AI agent 협업 지침](AGENTS.md)
- [5인 팀 Git workflow](docs/git-workflow.md)
- [파트별 개발 안내](docs/development.md)
- [검증 기록](docs/validation.md)
