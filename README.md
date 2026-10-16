# Glance-To-All

Web 클라이언트 + Core + Vision 모노레포의 최소 실행 뼈대입니다.

GitHub: [Team-Emergency-Crop/glance-to-all](https://github.com/Team-Emergency-Crop/glance-to-all)

- Web: TypeScript + Vite. 연결 확인 화면만 구현.
- Core: Python 3.11 / FastAPI. HTTP, WebSocket 세션, Vision gRPC 클라이언트.
- Vision: Python 3.11 / gRPC. 전송 health 확인과 인식 인터페이스.
- Core의 Voice·RAG, Web VAD, 검출·작품 판별·Qdrant·상용 API는 담당자가 추가합니다.

## 아키텍처 참고

[전체 아키텍처와 개발 경계](docs/architecture.md)에서 전체 목표 구조, 현재 실행 구조,
작품 인식·음성 끼어들기 흐름, 데이터 준비, 파트별 책임과 공통 계약을 확인할 수 있습니다.
현재 구현과 향후 개발 부분을 구분해 표시했습니다.

## 팀 협업 / AI agent 시작점

모든 팀원과 AI agent는 [AGENTS.md](AGENTS.md)를 먼저 읽고
[5인 팀 Git workflow](docs/git-workflow.md)에 따라 작업합니다.
GitHub Free에서 작업 브랜치 → PR → Squash merge로 운영합니다.
리뷰는 공통 영역·계약 변경 시 권장하며 필수 병합 조건은 아닙니다.
자동으로 AGENTS.md를 읽지 않는 도구에는 workflow 문서의 시작 지시문을 전달하세요.

## 실행

필요 도구: Python 3.11 이상(실제 앱은 uv가 Python 3.11을 준비), uv, Node.js 24.18.0/npm.
`uv`가 PATH에 없다면 `~/.local/bin/uv`도 실행 스크립트가 찾습니다.
아래 직접 `uv`를 호출하는 명령에서는 해당 경로로 바꾸거나 PATH에 추가하세요.

```bash
python3 scripts/bootstrap.py
python3 scripts/dev.py
```

첫 명령은 최소 의존성·각 Python 환경·공통 계약 생성·Web 의존성을 준비합니다.
두 번째 명령은 Vision·Core·Web을 함께 실행합니다. 종료는 Ctrl+C이며 실행한 자식 프로세스만 정리합니다.

- Web: http://127.0.0.1:5173
- Core OpenAPI: http://127.0.0.1:8000/docs
- Vision gRPC: 127.0.0.1:50051

포트가 사용 중이면 기존 프로그램을 종료하지 말고 환경 변수로 지정하세요.

```bash
CORE_PORT=18000 VISION_PORT=15051 WEB_PORT=15173 python3 scripts/dev.py
```

`.env.example`은 설정 설명용입니다. 자동으로 로드하지 않으며 실행 환경 변수로 주입합니다.
기본 실행은 localhost 개발용입니다. 휴대폰 Web 접속·카메라·마이크 실증에는 신뢰되는 HTTPS/WSS와 접속 주소 설정이 추가로 필요합니다.

## 확인

실행 중인 환경에서:

```bash
uv run --directory apps/core --locked python ../../scripts/smoke.py
npm --prefix apps/web run build
```

포트를 변경했다면 smoke 명령에도 같은 CORE_PORT를 전달합니다.
연결 테스트는 실제 HTTP/WebSocket/gRPC를 사용합니다. 인식 요청은 모델 미연결을 나타내는 HTTP 501 / gRPC UNIMPLEMENTED가 정상입니다.
`/api/health`는 Core 생존 확인, `/api/vision/status`는 gRPC 전송 확인입니다.
`/api/ready`는 AI 기능 미구현으로 503을 반환하며, 모델 준비 완료로 오인하지 않도록 구분했습니다.

## 구조와 파트별 작업 위치

```text
apps/web/                 Web UI, capture, vad, playback
apps/core/                api, orchestration, voice, rag, clients
apps/vision/              gRPC, pipeline, detection, identification
contracts/proto/          공통 wire 계약 정본
contracts/python/         생성된 메시지·gRPC 패키지
contracts/client-events/  최소 WebSocket 계약과 확장 메모
tools/contracts/          코드 생성 도구의 독립 환경
pipelines/                색인 구축·검출 모델 학습
experiments/              모델·RAG 비교 실험
data/manifests/           작은 카탈로그·산출물 버전 메타데이터
infra/                    시연 환경 구성 연결 위치
scripts/                  준비·전체 실행·연결 검사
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
현재 identity/사용자 인증·재연결 복원·입력 미디어·모델·음성·RAG는 미구현입니다.
의존성·계약 변경은 영향받는 부분을 확인하고, 필요한 영향·검증 결과만 PR에 짧게 남깁니다.

## 계약 재생성

```bash
uv run --directory tools/contracts --locked python ../../scripts/generate_contracts.py
```

생성 코드는 저장소에 포함하여 앱 실행 시 생성기를 요구하지 않게 합니다.
수정은 .proto에서 하고 재생성합니다. 도구와 런타임의 버전을 함께 확인하세요.

## 기준 문서

- [Notion 개발 아키텍처](https://app.notion.com/p/Glance-To-All-3f79bf34cd2980df8328d686082e9cbf)
- [전체 아키텍처와 개발 경계](docs/architecture.md)
- [AI agent 협업 지침](AGENTS.md)
- [5인 팀 Git workflow](docs/git-workflow.md)
- [파트별 개발 안내](docs/development.md)
- [검증 기록](docs/validation.md)
