# GTA 아키텍처와 개발 경계

## 시스템 구조

Rokid Glasses의 YodaOS-Sprite 위에서 AIUI의 Ink 런타임이 GTA Agent를 실행합니다.
Agent는 IMU 주시 판정과 카메라 촬영·업로드, 안경테 탭 입력, AIUI 음성 인식(STT), 수신 WAV 재생을 맡습니다.
Core는 세션의 현재 작품, 해설·질문 턴과 취소를 관리하고 Vision을 gRPC로 호출합니다.
해설·답변의 음성 합성은 서버의 Voice가 수행하며, Agent는 Core가 전송한 WAV 청크를 안경 스피커로 재생합니다.

```mermaid
flowchart LR
    subgraph GlassesInput["Rokid AIUI · 입력"]
        Motion["가속도·자이로 · 주시 판정"] --> Camera["주시 중 JPEG 촬영"]
        Tap["안경테 탭 · 마이크"] --> STT["AIUI STT"]
    end
    subgraph Server["GTA 서버"]
        Context["Core · 세션·현재 작품·턴·취소"]
        Vision["Vision · YOLO 검출 / DINOv2 유사도 비교"]
        Guide["RAG · 사전 작성 해설 우선"]
        RAG["실시간 RAG · 조건부 검색·재작성 / Qdrant / LLM"]
        Voice["Core Voice · 구절별 스트리밍 TTS"]
        Context -->|gRPC 인식 요청| Vision
        Vision -->|관측 결과| Context
        Context -->|자동 해설| Guide
        Guide -->|문안 적중| Voice
        Guide -->|미적중| RAG
        Context -->|질문·작품 문맥·대화 이력| RAG
        RAG -->|답변 텍스트| Voice
    end
    subgraph GlassesOutput["Rokid AIUI · 출력"]
        WAV["WAV 청크 수신·재생 큐"] --> Speaker["안경 스피커"]
    end
    Camera -->|HTTP · 같은 session_id| Context
    STT -->|WebSocket · question_text| Context
    Voice -->|WebSocket · WAV 바이너리| WAV
    WAV -->|playback_end / playback_abort| Context
```

### 작품을 보면 자동 해설

1. 프레임 업로드를 켠 Agent가 IMU로 주시(AIMING)를 판정한 동안 카메라를 켜고 JPEG를 전송합니다.
   한 번의 주시에서 3장 → 1초 → 3초 간격으로 촬영하며 NO_ARTWORK 2회면 그 주시에서는 멈춥니다.
   현재 안경 경로는 선명도 점수로 여러 프레임 중 하나를 고르지 않습니다.
2. Vision이 YOLO로 작품 영역을 검출하고 중앙 타깃을 크롭한 뒤 DINOv2 특징의 유사도와 S6 기준으로 판별합니다.
3. Core가 작품을 확정하고 세션의 제공 기록을 확인해 자동 해설 턴을 시작합니다.
   RAG는 작품·언어·KB 매핑이 맞는 사전 문안을 우선 사용하고, 미적중이면 실시간 검색·생성으로 진행합니다.
4. Core Voice가 해설을 구절별로 합성해 WAV 청크를 전송하고 Agent가 재생합니다.
   정상 재생 완료와 중단·오류는 `playback_end`·`playback_abort`로 Core에 알립니다.
   작품이 UNKNOWN·미확정이면 새 작품 해설을 생성하지 않습니다.

### 탭하고 질문하면 현재 작품에 대해 답변

1. 첫 탭에서 기존 로컬 출력을 중단하고 `speech_start`로 Core 턴을 시작합니다.
   두 번째 탭에서 AIUI 전사를 `question_text`로 제출합니다. Core STT는 실행하지 않습니다.
2. Core가 현재 작품 문맥과 대화 이력으로 RAG를 호출합니다. 설정에 따라 검색·질의 재작성을 판단하고,
   검색이 필요한 경우 Qdrant 근거와 현재 작품 설명을 답변 생성에 사용합니다.
3. Core Voice가 답변을 합성하고 Agent가 WAV 청크를 받는 대로 재생합니다.
4. 빈 전사·입력 취소는 `speech_misfire`로 질문을 닫습니다. 안경의 탭 경로는 기존 해설의 재생 위치를 보존·복귀하지 않습니다.
   Web 관람 화면의 `candidate_*`는 별도 경로로, 해설을 보류하고 빈 전사 등에서는 이어 듣기를 지원합니다.

## 구현 상태

| 경로 | 구현과 설정 |
| --- | --- |
| Rokid 질문·재생 | [안경 앱](../apps/glasses/README.md)의 기본 입력은 AIUI STT이며, `core_stt`는 PCM 비교 경로입니다. 출력은 두 경로 모두 Core TTS의 WAV입니다. |
| Rokid 카메라 | [촬영 모듈](../modules/vision-capture-js/README.md)과 같은 Core 세션의 HTTP 프레임 업로드가 연결돼 있습니다. `FRAMES_ENABLED=false`가 기본이며 `--frames`로 켭니다. `VISION_ATTENTION=true`가 기본이고, 끄면 고정 간격 촬영을 사용합니다. |
| 자동 해설 | [Core 음성 턴](../apps/core/src/glance_core/orchestration/voice_turn.py)이 `is_auto_commentary=True`를 전달합니다. [사전 문안](../apps/core/src/glance_core/rag/README.md#사전-자동-해설)은 KB 근거가 있는 16점의 한국어 해설이며 카탈로그 전체와 같은 수를 뜻하지 않습니다. |
| Vision | [파이프라인](../apps/vision/src/glance_vision/pipeline.py)에 검출·타깃·임베딩·판정이 연결돼 있습니다. 모델·색인은 별도로 준비하며 모델 미준비 시 인식은 HTTP 501입니다. |
| Web 개발 경로 | [Web](../apps/web/)의 관람·오디오·Vision·RAG 실험실과 PCM 입력·서버 STT/WAV 출력을 지원합니다. 계약은 [오디오–Core 연동](audio-core-handoff.md)과 [WebSocket 이벤트](../contracts/client-events/README.md)를 따릅니다. |
| 배포·산출물 | 기본 Compose는 Web+Caddy, Core, Vision, Qdrant를 실행합니다. [AIUI 자동 릴리스](../apps/glasses/README.md#github-자동-릴리스)는 main의 관련 변경으로 AIX·버전 메타데이터·체크섬을 게시합니다. 안경 설치는 별도입니다. |

코드 연결과 실기기 검증은 구분합니다. [촬영 모듈의 12/5 실기기 기록](../modules/vision-capture-js/README.md#주시-촬영-루프)은
`feat/glasses-version1` 빌드에서 작품 확정·자동 해설을 확인한 결과입니다. 현재 main 기반 앱에서의
촬영·음성 동시 동작과 실제 HTTP 업로드, 실제 스피커 지연·전체 E2E는 해당 빌드로 검증해야 합니다.
PC 검사와 실기기 측정의 경계·수집 절차는 [안경 앱 안내](../apps/glasses/README.md)를 따릅니다.

Core 세션은 WebSocket 연결에 속하며 재연결 시 새 세션을 생성합니다.
기본 Compose는 Caddy로 Web과 Core `/api`·`/ws` 프록시를 제공합니다.
`/api/health`는 생존·RAG/Voice 초기화 상태를 알리고 `/api/vision/status`는 gRPC 전송 상태를 확인합니다.
`recognition_ready=false`와 `/api/ready`의 503은 현재 Core의 고정 응답이므로 모델 준비 상태나 E2E 성공 판정으로 사용하지 않습니다.
서버 구성과 모델 준비는 [실행 안내](../README.md)와 [인프라 안내](../infra/README.md)를 참고합니다.

## 개발 파트와 계약

| 담당 | 책임과 작업 위치 |
| --- | --- |
| Glasses / Audio | 카메라·IMU·탭·AIUI STT·WAV 재생 제어와 실기기 검증. [Agent](../apps/glasses/), [AIUI 오디오 개발 기록](aiui-audio-start.md) |
| System / Integration | 세션, 현재 작품, 자동 해설 선택, 전사 처리, 턴·취소, Vision 호출. [Core](../apps/core/src/glance_core/) |
| Vision | 검출·판별, 후보와 Unknown, 모델 버전. [Vision](../apps/vision/src/glance_vision/), [gRPC 정의](../contracts/proto/glance/v1/vision.proto) |
| RAG | 작품별 지식 색인, 사전 해설, 검색·재작성 판단, 근거 기반 답변 생성. [RAG](../apps/core/src/glance_core/rag/), [지식 색인](../pipelines/knowledge-index/) |
| PM / Infra | 서버 실행·배포, 데이터 버전, 시연 환경과 검증 기록. [인프라](../infra/), [검증 기록](validation.md) |

Core와 Vision은 각자 Python 환경을 사용합니다. Voice와 RAG는 Core 환경을 공유합니다.
`session_id`는 Core가 발급하며 카메라 요청과 질문을 같은 관람 세션에 연결합니다.
`frame_seq`는 프레임을 보내는 클라이언트가 부여하고, `turn_id`와 현재 작품 문맥은 Core가 관리합니다.
WebSocket 이벤트 정본은 [Core 이벤트 정의](../apps/core/src/glance_core/api/events.py)입니다.

## 오프라인 데이터 준비

실시간 서버와 데이터 준비/학습 작업의 실행·의존성을 분리합니다.
이미지 인덱스와 텍스트 RAG Vector DB · Qdrant는 서로 다른 저장소이며 `artwork_id`로 연결합니다.

```mermaid
flowchart LR
    Source["기준 이미지 · 작품 설명 · 출처"]
    Catalog["작품 카탈로그 · 공통 artwork_id"]
    VisionIndex["pipelines/vision-index"]
    Knowledge["pipelines/knowledge-index · 정제 / 분할 / Embedding API"]
    Train["pipelines/vision-training · 현장 사진 / 검출 fine-tune"]
    Images[("이미지 검색 인덱스")]
    Texts[("텍스트 RAG Vector DB · Qdrant")]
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

작품별 사전 작성 해설도 같은 `artwork_id`를 기준으로 연결합니다.

[저장소 실행 안내](../README.md) · [파트별 개발 안내](development.md)
