# GTA 아키텍처와 개발 경계

2026-11-30 최종 구조도 기준입니다. 아래의 **최종 설계**는 GTA의 동작을 정의합니다.
저장소에서 확인한 구현과 실기기 검증 범위는 [구현 상태](#구현-상태)에 기록합니다.

## 최종 설계

Rokid Glasses의 YodaOS-Sprite 위에서 AIUI의 Ink 런타임이 GTA Agent를 실행합니다.
Agent는 카메라 프레임 선별, 안경테 탭 입력, AIUI 음성 인식(STT), AIUI 음성 합성(TTS)과 재생을 맡습니다.
Core는 관람 세션의 현재 작품, 해설·질문 턴과 취소를 관리하고 Vision을 gRPC로 호출합니다.
서버와 Agent 사이에는 작품 인식용 프레임, 질문 전사, 해설·답변 텍스트가 오갑니다.

```mermaid
flowchart LR
    subgraph GlassesInput["Rokid AIUI · 입력"]
        Camera["카메라 프레임"] --> Attention["흔들림·주시 판단 및 프레임 선별"]
        Tap["안경테 탭 · 마이크"] --> STT["AIUI STT"]
    end
    subgraph Server["GTA 서버"]
        Vision["Vision · YOLO 검출 / DINOv2 유사도 비교"] -->|관측 결과| Context["Core · 세션의 현재 작품"]
        Context --> Guide["작품별 사전 작성 해설"]
        Intent["Core · 질문·빈 전사 판별"] -->|질문| RAG["Qdrant 하이브리드 검색 / LLM"]
        Context -->|"현재 작품 문맥"| RAG
    end
    subgraph GlassesOutput["Rokid AIUI · 출력"]
        TTS["AIUI TTS · 구절 단위 합성"] --> Speaker["안경 스피커"]
    end
    Attention -->|선별 프레임| Context
    Context -->|gRPC 인식 요청| Vision
    STT -->|전사 텍스트| Intent
    Guide -->|해설 구절| TTS
    RAG -->|답변 구절| TTS
    Intent -.->|빈 전사 · 기존 해설 재개| TTS
```

### 작품을 보면 자동 해설

1. GTA Agent가 카메라 프레임을 얻고, 흔들림과 주시 여부를 판단해 선명한 프레임만 전송합니다.
2. Vision이 YOLO로 작품 영역을 검출한 뒤, DINOv2 특징의 유사도를 비교해 작품을 판별합니다.
3. Core가 작품을 확정하면 세션의 현재 작품을 갱신하고, 작품별로 미리 준비한 해설을 사용합니다. 작품이 미확정이면 자동 해설을 시작하지 않습니다.
4. Agent가 해설 구절을 AIUI TTS로 합성하고 준비되는 대로 안경 스피커에서 재생합니다.

### 탭하고 질문하면 현재 작품에 대해 답변

1. 안경테 탭으로 발화 시작과 끝을 지정하고, Agent가 AIUI STT로 얻은 전사 텍스트를 서버에 전달합니다.
2. 서버가 질문을 처리할 때는 세션의 현재 작품 문맥을 사용합니다. Qdrant 하이브리드 검색 결과를 근거로 LLM이 답변을 생성합니다.
3. Agent가 답변 구절을 받는 대로 AIUI TTS로 합성해 재생합니다.
4. 해설 중 첫 탭은 재생을 일시 정지합니다. 유효한 질문이면 기존 해설을 취소하고 답변으로 넘어갑니다. 빈 전사면 질문을 건너뛰고 보류한 해설을 이어 재생합니다.

## 구현 상태

2026-11-30에 확인한 기본 브랜치는 `44210d4`입니다.

| 경로 | 확인한 코드와 동작 |
| --- | --- |
| Rokid 초기 통합 | [`apps/glasses`](../apps/glasses/)에 안경테 탭, Core WebSocket 세션, PCM 질문 송신, WAV 수신·재생을 연결한 Agent가 있습니다. 이 버전은 Core에서 STT·TTS를 수행합니다. |
| Rokid 전사 텍스트 입력 | [PR #132](https://github.com/Team-Emergency-Crop/glance-to-all/pull/132)에 AIUI STT와 전사 제출이 있습니다. 출력은 이 변경에서도 Core TTS의 WAV입니다. |
| Web 개발 경로 | [Web](../apps/web/)의 관람·오디오·Vision·RAG 실험실과 Core의 PCM/WAV 경로는 브라우저에서 검증할 때 사용합니다. [오디오–Core 연동](audio-core-handoff.md)과 [WebSocket 이벤트 계약](../contracts/client-events/README.md)을 참고합니다. |
| 서버 | [Core](../apps/core/)는 HTTP 프레임 입력, WebSocket 세션, Vision gRPC, Voice·RAG를 제공합니다. [Vision](../apps/vision/) 모델과 [RAG](rag-core-handoff.md) 공급자·색인은 실행 환경에서 설정합니다. |

이 기본 브랜치와 PR #132에서 확인한 범위로는 글라스 카메라·프레임 선별, 사전 작성 해설과 텍스트 구절 출력, AIUI TTS, 빈 전사 후 해설 복귀의 실기기 통합 결과가 확인되지 않았습니다.
최종 글라스 경로의 이벤트 이름·페이로드를 정할 때는 [Core 이벤트 정의](../apps/core/src/glance_core/api/events.py)와 Agent의 생산·소비 코드를 함께 맞춥니다.

기본 Compose는 Web 정적 파일과 Core의 `/api`·`/ws` 프록시를 Caddy로 제공합니다.
Vision 모델이 없으면 프레임 인식 요청은 HTTP 501을 반환합니다. Core 세션은 연결에 속하며 재연결 시 새 세션을 생성합니다.
서버 구성과 모델 준비는 [실행 안내](../README.md)와 [인프라 안내](../infra/README.md)를 참고합니다.

## 개발 파트와 계약

| 담당 | 책임과 작업 위치 |
| --- | --- |
| Glasses / Audio | 카메라·탭·AIUI STT/TTS·재생 제어와 실기기 검증. [Agent](../apps/glasses/), [AIUI 오디오 개발 기록](aiui-audio-start.md) |
| System / Integration | 세션, 현재 작품, 자동 해설 선택, 전사 처리, 턴·취소, Vision 호출. [Core](../apps/core/src/glance_core/) |
| Vision | 검출·판별, 후보와 Unknown, 모델 버전. [Vision](../apps/vision/src/glance_vision/), [gRPC 정의](../contracts/proto/glance/v1/vision.proto) |
| RAG | 작품별 지식 색인, 하이브리드 검색, 근거 기반 답변 생성. [RAG](../apps/core/src/glance_core/rag/), [지식 색인](../pipelines/knowledge-index/) |
| PM / Infra | 서버 실행·배포, 데이터 버전, 시연 환경과 검증 기록. [인프라](../infra/), [검증 기록](validation.md) |

Core와 Vision은 각자 Python 환경을 사용합니다. Voice와 RAG는 Core 환경을 공유합니다.
`session_id`는 Core가 발급하며 카메라 요청과 해당 관람 세션을 연결합니다.
`frame_seq`는 프레임을 보내는 클라이언트가 부여하고, `turn_id`와 현재 작품 문맥은 Core가 관리합니다.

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
