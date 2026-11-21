# 전체 아키텍처와 개발 경계

설계 기준 2026-10-16, Compose 실행 구성 갱신 2026-10-26. 개발 시 이 문서의 **목표 구조**와 **현재 구현**을 구분해 참고합니다.
Mermaid 도식은 GitHub에서 렌더링되며, Markdown 소스를 수정해 함께 갱신합니다.

## 전체 목표 구조

초기 실행 경계는 Web, Core, Vision입니다. Core 내부의 Voice·RAG는 함수로 연결하고,
Vision은 별도 프로세스와 Python 환경에서 gRPC로 호출합니다.
아래는 앞으로 연결할 기능까지 포함한 목표 구조이며, 기능 완료를 나타내지 않습니다.
Backend의 단일/복수 머신 배치와 OS·GPU·메모리는 아직 미정입니다.

```mermaid
flowchart TB
    subgraph WEB["Web 클라이언트 · apps/web · TypeScript"]
        Camera["카메라 · 프레임 추출"]
        Mic["마이크 · 브라우저 VAD"]
        Player["오디오 수신 · 재생 큐"]
    end

    subgraph CORE["Core 프로세스 · apps/core · Python 3.11 · 독립 uv 환경"]
        API["FastAPI · HTTP / WebSocket"]
        Orch["Orchestrator · 세션 / 작품 문맥 / 턴 / 취소"]
        Voice["Voice · STT / TTS 어댑터"]
        RAG["RAG · 검색 / 근거 / 설명 생성"]
        API <--> Orch
        Orch <--> Voice
        Orch <--> RAG
    end

    subgraph VISION["Vision 프로세스 · apps/vision · Python 3.11 · 독립 uv 환경"]
        RPC["Vision gRPC 서버"]
        Detect["로컬 영역 검출 · crop"]
        Identify["ArtworkIdentifier · 판별 구현 교체"]
        Local["선택안 A · 로컬 모델 / 이미지 검색"]
        Remote["선택안 B · 상용 멀티모달 API 판별"]
        RPC --> Detect --> Identify
        Identify -.-> Local
        Identify -.-> Remote
    end

    subgraph DATA["공통 artwork_id로 연결하는 데이터 · 저장 방식 일부 미정"]
        Catalog[("작품 카탈로그 · 메타데이터 / 기준 이미지")]
        ImageIndex[("이미지 검색 인덱스 · 로컬 검색 선택 시")]
        TextIndex[("텍스트 RAG Vector DB · Qdrant 예정")]
    end

    subgraph CLOUD["상용 API · 서버에서 호출"]
        SpeechAPI["STT / TTS API"]
        TextAPI["설명 생성 LLM / 텍스트 Embedding API"]
        IdentifyAPI["작품 판별용 멀티모달 API · 선택안 B"]
    end

    Camera -->|"HTTP · JPEG 프레임"| API
    Mic -->|"WebSocket · 음성 / VAD 이벤트"| API
    API -->|"WebSocket · 응답 / 오디오 청크"| Player
    Player -.->|"재생 상태 · 전송 계약 예정"| API
    Orch <-->|"gRPC · RecognizeFrame"| RPC
    Voice <--> SpeechAPI
    RAG <--> TextAPI
    RAG <--> TextIndex
    RAG --> Catalog
    Identify --> Catalog
    Local <--> ImageIndex
    Remote <--> IdentifyAPI
```

선택안 A와 B는 두 개를 반드시 동시에 운영한다는 뜻이 아닙니다.
작품 판별 방식은 데이터셋·정확도·지연·비용을 비교한 뒤 선정합니다.
상용 판별 API도 작품 카탈로그의 유효한 `artwork_id`로 결과를 정규화해야 합니다.
전체 데이터셋 전달·후보 검색·프롬프트 구성 방식은 별도 설계가 필요합니다.
**작품 판별 API**와 **해설 생성 LLM**은 역할과 호출 조건이 다릅니다.

## 현재 실행 가능한 구조

현재 통합 경로는 연결 확인용 scaffold입니다. 기본 Compose는 Caddy가 Web 정적 파일과 `/api`·`/ws` 프록시를 제공합니다.
개발용 Compose 설정에서는 Vite가 같은 경로를 Core에 전달합니다.
프레임 업로드 API는 구현되어 있으나 Web의 실제 카메라 업로드 UI는 아직 없습니다.

```mermaid
flowchart LR
    Browser["브라우저 · 개발 연결 확인 화면"]
    Vite["Web · localhost:8080 · Caddy / 개발 시 Vite"]
    Core["Core · core:8000 · 1 worker"]
    Sessions["메모리 SessionStore · 세션 ID / 다음 frame_seq"]
    Vision["Vision gRPC · vision:50051"]
    Stub["VisionPipeline · S2 검출 → S3 크롭 → S5 검색 → S6 판정"]

    Browser --> Vite
    Vite <-->|"HTTP / WebSocket proxy"| Core
    Core <--> Sessions
    Core <-->|"gRPC · health / RecognizeFrame"| Vision
    Vision --> Stub
    Stub -->|"outcome · candidates (모델 파일 없으면 UNIMPLEMENTED → HTTP 501)"| Core
```

| 경계 / 기능 | 현재 동작 | 개발 시 참고 |
| --- | --- | --- |
| `GET /api/health` | Core 생존 확인, `mode=scaffold` | AI 기능 준비 완료와 구분 |
| `GET /api/vision/status` | gRPC transport health 확인 | `recognition_ready=false` |
| `GET /api/ready` | HTTP 503 | 인식·음성·RAG 미연결 |
| `WS /ws/session` | `session.created`, `ping` → `pong`, 음성 턴, 자동 해설(`turn_start.artwork_id`), `playback_end`·`playback_abort` 수신, 미지원 이벤트 오류 | 이벤트 계약은 [오디오–Core 연동](audio-core-handoff.md#자동-해설-이벤트-계약). 연결이 닫히면 세션 제거 |
| `POST /api/sessions/{session_id}/frames?frame_seq=N` | 활성 세션·JPEG Content-Type·크기·번호 검증 후 Vision 호출 | Vision 모델(`data/artifacts/vision`)이 있으면 판정 결과, 없으면(CI·Compose 기본) HTTP 501 |
| Voice·RAG·VAD·미디어 재생 | 확장 위치와 설명만 존재 | 실제 SDK·이벤트·모델은 담당자가 추가 |

Core와 Vision은 각각 `pyproject.toml`·`uv.lock`·`.venv`를 갖습니다.
루트 uv workspace는 두지 않으며 Voice·RAG는 현재 Core의 환경을 공유합니다.
세션은 Core 한 worker의 메모리에만 있고 재시작·재연결 시 복원되지 않습니다.
개발 실행은 localhost용이며, 모바일 접속에는 HTTPS/WSS·주소·권한 설정을 추가해야 합니다.
기본 포트와 실행 설정은 [Compose 안내](../infra/README.md)를 따릅니다. Core·Vision 포트는 외부에 공개하지 않습니다.

## 작품 인식에서 자동 해설까지 · 목표 흐름

현재 RPC 계약은 프레임 하나에 관측 결과 하나를 반환합니다.
Vision이 후보를 반환하고 **현재 작품을 확정하는 책임은 Core**에 있습니다.
아래의 작품 확정·RAG·음성 생성 단계는 향후 구현 대상입니다.

```mermaid
sequenceDiagram
    autonumber
    participant Web as Web · 카메라
    participant Core as Core · API / Orchestrator
    participant Vision as Vision · 검출 / 판별
    participant RAG as Core 내부 RAG
    participant Voice as Core 내부 Voice

    Web->>Core: 세션 연결 후 JPEG + frame_seq 전송
    Core->>Vision: RecognizeFrame(session_id, request_id, frame_seq, image)
    Vision->>Vision: 로컬 영역 검출 → 중앙 타깃 crop → 임베딩 검색 → 판정
    Vision-->>Core: outcome + candidates + selected_artwork + model_version
    Core->>Core: 세션 유효성 / 응답 순서 / 확정 조건 검증
    alt 미확정 · UNKNOWN · NO_ARTWORK
        Core-->>Web: 관측 상태 안내 · 해설 LLM 호출하지 않음
    else 작품 확정 및 해설 시작 조건 충족
        Core->>Core: artwork_id / 문맥 버전 / turn_id 확정
        Core->>RAG: 불변 TurnContext + 자동 해설 요청
        RAG->>RAG: 작품 지식 검색 → 근거 기반 LLM 스트림
        RAG-->>Core: 텍스트 스트림
        Core->>Voice: 텍스트를 TTS 어댑터로 전달
        Voice-->>Core: 오디오 청크
        Core-->>Web: 턴 식별 정보가 붙은 청크 스트림
    end
```

작품 전환·연속 프레임 확정·동일 작품 중복 설명·재방문 정책은 Core에 둡니다.
자동 해설 중복 억제와 A→B→A 재방문은 [합의된 자동 해설 정책](audio-core-handoff.md#자동-해설-정책)을 따릅니다.
관측·확정 임계값은 실측 후 조정하며, Web과의 문맥·재생 결과 이벤트 연결은 해당 정책과 현재 구현을 구분해 진행합니다.
새로 수신하는 `frame_seq` 검증은 현재 구현되어 있지만,
**동시 RPC의 늦은 응답 폐기·문맥 전환·턴 취소는 아직 구현되지 않았습니다.**

## 음성 질문과 끼어들기 · 목표 흐름

VAD는 브라우저에서 실행합니다. Web은 사용자 발화 시작 시 재생을 즉시 멈추고,
Core는 별도로 진행 중인 생성 작업과 응답을 정리합니다.
아래 메시지는 동작 설명이며 실제 WebSocket 이벤트 이름·오디오 포맷은 아직 확정하지 않았습니다.

```mermaid
sequenceDiagram
    autonumber
    participant Web as Web · VAD / 재생 큐
    participant Core as Core · Orchestrator
    participant Voice as Core 내부 Voice · 상용 STT / TTS
    participant RAG as Core 내부 RAG · 상용 LLM

    Web->>Web: speech start 감지 → 재생 중단 / 큐 비우기
    Web->>Core: 발화 시작 + client_utterance_id
    Core->>Core: 기존 턴 무효화 / 새 turn_id 발급
    Core->>Voice: 이전 턴 작업 취소
    Core->>RAG: 이전 턴 작업 취소
    Web->>Core: 입력 음성 및 발화 종료
    Core->>Voice: STT 요청
    Voice-->>Core: 인식 텍스트
    alt 유효한 작품 문맥 있음
        Core->>RAG: TurnContext + 질문
        RAG-->>Core: 근거 기반 답변 텍스트 스트림
        Core->>Voice: TTS 생성
        Voice-->>Core: 오디오 청크
        Core-->>Web: session_id / turn_id / 문맥 버전 / chunk_seq
        Web->>Web: 현재 턴 검증 → 순서대로 재생
    else 유효한 작품 문맥 없음
        Core-->>Web: 작품 재인식 안내 · 해설 LLM 호출하지 않음
    end
    Note over Web,RAG: 취소 후 도착한 이전 턴 응답도 Core와 Web에서 폐기
```

외부 API가 즉시 취소되지 않더라도 이전 결과는 재생되지 않아야 합니다.
실제 음성 청크 규격·텍스트 분할·버퍼링·유실/중복 처리·서버 작업 취소 방식은 구현 시 계약에 추가합니다.

## 오프라인 데이터 준비 · 목표 흐름

실시간 서버와 데이터 준비/학습 작업의 실행·의존성을 분리합니다.
이미지 인덱스와 텍스트 RAG Vector DB는 서로 다른 저장소이며 `artwork_id`로 연결합니다.

```mermaid
flowchart LR
    Source["기준 이미지 · 작품 설명 · 출처"]
    Catalog["작품 카탈로그 · 공통 artwork_id"]
    VisionIndex["pipelines/vision-index · 로컬 검색 선택 시"]
    Knowledge["pipelines/knowledge-index · 정제 / 분할 / Embedding API"]
    Train["pipelines/vision-training · 현장 사진 / 검출 fine-tune"]
    Images[("이미지 검색 인덱스")]
    Texts[("텍스트 RAG Vector DB")]
    Weights["검출 모델 가중치"]
    Manifest["data/manifests · 데이터 / 모델 / 색인 버전 참조"]

    Source --> Catalog
    Catalog --> VisionIndex --> Images
    Catalog --> Knowledge --> Texts
    Source --> Train --> Weights
    Images -.-> Manifest
    Texts -.-> Manifest
    Weights -.-> Manifest
```

학습·평가 데이터 분리, 출처·이용조건, 판별 대상 카탈로그 버전을 기록합니다.
원본 미디어·가중치·대형 색인은 Git에 넣지 않고 별도 저장소를 사용하며 manifest로 연결합니다.
상용 작품 판별 API를 선택하면 로컬 이미지 임베딩/색인 경로는 대체할 수 있습니다.

## 개발 파트별 책임과 코드 위치

| 담당 | 책임 | 작업 위치 |
| --- | --- | --- |
| Web / Audio | 입력 권한, 카메라, VAD, 음성 전송, 재생·즉시 중단 | [Web](../apps/web/src/), [Voice](../apps/core/src/glance_core/voice/) |
| System / Integration | HTTP/WS, 세션, 작품 확정, 상태 전이, 턴·취소, Vision 호출 | [Core](../apps/core/src/glance_core/), [Orchestration](../apps/core/src/glance_core/orchestration/) |
| Vision | 검출·crop, 작품 판별, 후보·Unknown 반환, 모델 버전 | [Vision](../apps/vision/src/glance_vision/), [ArtworkIdentifier](../apps/vision/src/glance_vision/identification/interface.py) |
| RAG | 작품 지식 검색, 근거, LLM 연동·스트리밍 | [RAG](../apps/core/src/glance_core/rag/), [지식 색인](../pipelines/knowledge-index/) |
| PM / Infra | 실행 환경·계약·데이터 버전·측정·시연 재현 | [scripts](../scripts/), [infra](../infra/), [contracts](../contracts/) |

공통 문맥은 공유 전역 객체를 프로세스끼리 직접 수정하는 방식으로 운영하지 않습니다.
Core가 원본 상태를 소유하고, 작업 시작 시 필요한 불변 문맥 사본을 전달합니다.
Vision은 관측 결과만 반환하며 Voice·RAG도 현재 작품이나 활성 턴을 직접 바꾸지 않습니다.

| 식별자 | 부여 / 변경 책임 | 용도와 현재 범위 |
| --- | --- | --- |
| `session_id` | Core | WebSocket 세션 연결, HTTP 프레임·RPC 연계; 현재 구현 |
| `request_id` | Core의 RPC 호출부 | RPC마다 새 UUID; 현재 구현, 중복 재시도 정책은 미정 |
| `frame_seq` | Web/호출 클라이언트 | 세션 내 단조 증가; Core가 과거 번호 거부, 실제 카메라 루프는 미구현 |
| `artwork_id` | 오프라인 카탈로그, Core가 현재 작품 선택 | 이미지·텍스트 지식 연결; 계약만 존재 |
| `turn_id`, `artwork_context_version` | Core Orchestrator | 턴·작품 문맥 식별; 공통 proto 정의만 존재, 런타임 미구현 |
| `client_utterance_id` | Web | 발화 구분; 향후 WS 계약에 추가 |
| `chunk_seq` | 서버 청크 생성 경로 | 턴 내 재생 순서; 범위·시작값·메시지 형식은 향후 계약에 정의 |

RPC 정본: [common.proto](../contracts/proto/glance/v1/common.proto),
[vision.proto](../contracts/proto/glance/v1/vision.proto).
WebSocket 현재 정본: [이벤트 안내](../contracts/client-events/README.md),
[입력 검증 코드](../apps/core/src/glance_core/api/events.py).
변경 시 계약과 생산자·소비자를 함께 수정하고 생성 코드를 재생성합니다.

## 구현 순서와 남은 결정

1. Web 카메라 → Core → Vision 실제 인식과 작품 상태 전이를 연결합니다.
2. 작품별 RAG·LLM·TTS 스트림을 붙이고 브라우저의 실제 오디오 출력을 확인합니다.
3. Web VAD·음성 입력·STT·끼어들기·늦은 청크 폐기를 연결합니다.
4. 모바일 HTTPS/WSS·권한·백그라운드·연결 복구와 시연 환경을 검증합니다.

위 순서는 통합 확인을 위한 제안이며 파트별 개발은 병행할 수 있습니다.
다음 항목은 담당자 검증과 팀 결정이 필요합니다.

- 시연 OS·CPU/GPU·메모리·CUDA, Vision 지연 및 Core와의 자원 경합, 단일/복수 머신 배치.
- 작품 판별 API/로컬 방식, 검출·임베딩 모델, 신뢰도/확정/재방문 정책.
- 카탈로그 저장 형식, Qdrant 운영 방식, 데이터·모델 산출물 저장소와 버전 관리.
- 브라우저 VAD 라이브러리·모델 배포·모바일 호환성, 음성 코덱과 스트리밍 계약.
- 재연결·세션 복원·인증, 큐 한도·프레임 간격·동시 요청 수·취소·오류/재시도 정책.

Voice·RAG를 별도 서비스로 나누는 것은 로컬 모델/패키지 충돌, 독립 재시작·배포,
측정된 자원 경합 등의 필요가 확인될 때 검토합니다. 현재 두 모듈을 위한 별도 gRPC 서버는 없습니다.

[실행 안내](../README.md) · [파트별 개발 안내](development.md) · [연결 검증 기록](validation.md)
