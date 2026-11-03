# RAG–Core 연동

2026-11-03 기준, Core가 실제 검색·생성 인스턴스를 생성하고 종료하기 위한 안내입니다.
현재 공개된 클래스와 환경변수를 기준으로 설명합니다. 이 문서 추가만으로 정식 음성 경로의
`FakeRag`가 교체되지는 않습니다.

## 현재 연결 상태

| 경로 | 현재 사용하는 구현 |
| --- | --- |
| `/ws/session` → 음성 턴 | `app.state.rag = FakeRag()` |
| `/api/rag-lab/*` → 실험실 | `app.state.rag_lab`이 실제 어댑터와 `RagService`를 조립 |
| 공통 RAG | `adapters.py`의 실제 공급자 호출, `service.py`의 실행 흐름을 재사용 가능 |

실험실의 `LabRuntime`에는 11개 시나리오 매핑, 실험 프리셋, 별도 메모리 세션과 화면용
관찰 정보가 있습니다. 정식 Core의 `app.state.rag`에 `LabRuntime`을 넣거나
`lab/runtime.py`의 비공개 `_make_service()`를 운영 진입점으로 사용하지 않습니다.
`trace.py`는 선택적인 실행 관찰 기능이며, 일반 검색·생성에 관찰자를 넣을 필요는 없습니다.

## 환경변수

공유 예시는 [apps/core/.env.example](../apps/core/.env.example), 설정 정본은
[rag/config.py](../apps/core/src/glance_core/rag/config.py)입니다.
`RagSettings.from_env()`는 프로세스 환경변수만 읽고 `.env` 파일을 직접 로드하지 않습니다.
Compose는 서버의 `apps/core/.env`를 Core 컨테이너에 주입하며, 호스트에서 실행할 때는
`uv run --project apps/core --locked --env-file apps/core/.env ...`처럼 명시적으로 전달합니다.

### 공급자와 DB 연결

| 이름 | 코드 기본값 | 용도·설정 조건 |
| --- | --- | --- |
| `RAG_QDRANT_URL` | `http://localhost:6333` | Core 컨테이너에서는 `http://qdrant:6333`, 호스트 직접 실행에서는 기본 주소를 사용합니다. |
| `RAG_QDRANT_COLLECTION` | `glance_text_v1` | 미리 적재한 Dense collection 이름입니다. |
| `RAG_QDRANT_API_KEY` | 빈 문자열 | 인증을 사용하는 Qdrant 서버에서만 필요합니다. 현재 로컬 구성은 비워 둡니다. |
| `RAG_EMBEDDING_MODEL` | `text-embedding-3-small` | 질의 임베딩 모델. 문서 색인의 모델과 같아야 합니다. |
| `RAG_EMBEDDING_DIMENSIONS` | `1536` | 질의·문서 벡터 차원과 collection 설정이 같아야 합니다. |
| `RAG_EMBEDDING_API_KEY` | 빈 문자열 | 질의 임베딩에 사용할 OpenAI 키입니다. 아래 Dense 조립 예제에서는 필수입니다. |
| `RAG_LLM_MODEL` | `gpt-6-luna` | 답변 생성 모델입니다. |
| `RAG_LLM_API_KEY` | 빈 문자열 | 답변 생성·질의 재작성용 OpenAI 키입니다. |
| `RAG_REWRITE_MODEL` | `gpt-6-luna` | 재작성을 켰을 때 사용할 모델입니다. 키는 `RAG_LLM_API_KEY`를 공유합니다. |
| `RAG_DECISION_MODEL` | `jev-1.14.0` | 조건부 검색·재작성의 공통 판단 모델입니다. |
| `RAG_DECISION_API_KEY` | 빈 문자열 | 검색 또는 재작성 정책이 `conditional`일 때 필요한 TypeSafe 키입니다. |
| `RAG_TIMEOUT_SECONDS` | `30` | 외부 단계 호출·다음 생성 delta 대기의 제한 시간입니다. 턴 전체 제한 시간은 아닙니다. |

`OPENAI_API_KEY`, `TYPESAFE_API_KEY`, `GEMINI_API_KEY`를 RAG 키의 대체값으로 자동 사용하지 않습니다.
같은 OpenAI 키를 임베딩·생성에 사용하려면 두 `RAG_*_API_KEY` 변수에 각각 명시합니다.
`RAG_SMOKE_REUSE_LLM_KEY`는 테스트 전용 옵션이며 공통 어댑터에는 적용되지 않습니다.
키는 개인 `.env`나 서버 환경에서 관리하고 로그·클라이언트 응답·공유 문서에 넣지 않습니다.

### 실행 정책

| 이름 | 기본값 | 의미 |
| --- | --- | --- |
| `RAG_RETRIEVAL_POLICY` | `always` | `always` 또는 `conditional`. 검색 수행 여부를 정합니다. |
| `RAG_REWRITE_MODE` | `off` | `off`, `always`, `conditional`. 검색 경로의 질의 재작성 정책입니다. |
| `RAG_RETRIEVAL_MODE` | `dense` | 검색 방식입니다. 현재 실제 어댑터 조합은 Dense를 지원합니다. |
| `RAG_DENSE_CANDIDATES` | `20` | Dense 검색 후보 수입니다. |
| `RAG_FINAL_K` | `5` | 생성기에 전달할 최종 근거 수입니다. |
| `RAG_MIN_DECISION_CONFIDENCE` | `0.7` | Jev 판단을 적용할 기준입니다. 정답 확률이 아닙니다. |
| `RAG_RERANK_ENABLED` | `false` | 현재 실제 조립 예제에서는 비활성으로 사용합니다. |

항상 검색·재작성 끔의 기준 설정에서는 Jev를 호출하지 않습니다. 두 판단을 사용할 때는
아래처럼 설정하고 `RAG_DECISION_API_KEY`를 준비합니다.

```dotenv
RAG_RETRIEVAL_POLICY=conditional
RAG_REWRITE_MODE=conditional
```

조건부 정책이 하나라도 있으면 Jev 한 번의 결과를 공유합니다. 검색 생략 시 재작성도 생략합니다.
낮은 confidence 또는 복구 가능한 판단 오류는 원질의 검색·재작성 생략으로 돌아갑니다.
검색·재작성·생성 자체의 실패와 취소를 정상적인 근거 부족으로 바꾸지는 않습니다.

`RAG_BM25_CANDIDATES`(20), `RAG_RRF_K`(2), `RAG_RERANK_CANDIDATES`(20),
`RAG_RERANKER_MODEL`, `RAG_RERANKER_API_KEY`도 설정 클래스에 있지만,
실제 BM25 색인·reranker 어댑터는 아직 없습니다. 설정만 바꿔 활성화하지 않습니다.
폐기된 `RAG_ROUTING_MODE`, `RAG_REWRITE_DECIDER`가 환경에 있으면 빈 값이어도 설정 오류가 납니다.

실험실은 화면의 프리셋에 따라 검색·재작성 정책을 덮어쓰고 Dense·재정렬 끔을 강제합니다.
정식 Core에서는 아래처럼 환경 설정을 그대로 반영하는 조립 경계를 사용합니다.

## 실제 RAG 인스턴스 생성·종료 예제

현재 저장소에는 운영용 `open_rag()` 또는 `create_rag_runtime()` 함수가 별도로 없습니다.
**아래는 기존 공개 클래스만 사용한 인수용 조립 예제**입니다. RAG 측 공통 팩토리로 분리하거나
Core의 조립 코드에 반영한 뒤 사용합니다. 이 문서에서 예제를 실행한 것은 아닙니다.

```python
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager

import httpx

from glance_core.rag import RagService, RagSettings
from glance_core.rag.adapters import (
    JevDecisionModel,
    OpenAIQueryEmbedder,
    OpenAITextModel,
    QdrantDenseStore,
)
from glance_core.rag.config import RagConfigurationError, RetrievalMode, RewriteMode
from glance_core.rag.llm import PromptAnswerGenerator, PromptQueryRewriter
from glance_core.rag.retriever import ConfigurableRetriever, StaticArtworkResolver


@asynccontextmanager
async def open_rag(
    artwork_to_record_ids: Mapping[str, Sequence[str]],
) -> AsyncIterator[RagService]:
    settings = RagSettings.from_env()
    if settings.retrieval_mode != RetrievalMode.DENSE or settings.rerank_enabled:
        raise RagConfigurationError("현재 운영 조립 예제는 Dense·재정렬 끔만 지원합니다")
    if not artwork_to_record_ids:
        raise RagConfigurationError("확정한 작품과 KB record_ids의 매핑이 필요합니다")

    required = {
        "RAG_EMBEDDING_API_KEY": settings.embedding_api_key,
        "RAG_LLM_API_KEY": settings.llm_api_key,
    }
    if settings.requires_decision:
        required["RAG_DECISION_API_KEY"] = settings.decision_api_key
    missing = [name for name, value in required.items() if not value]
    if missing:
        raise RagConfigurationError("필수 RAG 설정 누락: " + ", ".join(missing))

    resolver = StaticArtworkResolver(artwork_to_record_ids)
    async with httpx.AsyncClient(
        timeout=settings.timeout_seconds,
        follow_redirects=False,
        limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
    ) as client:
        store = QdrantDenseStore(settings, client)
        await store.check_collection()
        retriever = ConfigurableRetriever(
            settings,
            embedder=OpenAIQueryEmbedder(settings, client),
            dense_store=store,
        )
        generator = PromptAnswerGenerator(OpenAITextModel(settings, client))
        decision = (
            JevDecisionModel(settings, client)
            if settings.requires_decision else None
        )
        rewriter = (
            PromptQueryRewriter(
                OpenAITextModel(settings, client, model=settings.rewrite_model)
            )
            if settings.rewrite_mode != RewriteMode.OFF else None
        )
        yield RagService(
            settings,
            resolver=resolver,
            retriever=retriever,
            generator=generator,
            decision_model=decision,
            rewriter=rewriter,
        )
    # 정상 종료·초기화 실패·예외 발생 시 모두 공유 클라이언트를 닫습니다.
```

`always` 재작성은 Jev 없이도 사용할 수 있으므로, rewriter 생성 조건은
`settings.requires_decision`이 아니라 `settings.rewrite_mode != RewriteMode.OFF`입니다.
이 예제는 시작 시 키 누락·미지원 모드·DB 연결/계약 오류를 예외로 전달합니다.
실제 공급자의 키 권한까지 시작 시 유료 호출로 검사하지는 않습니다.
OpenAI 생성 어댑터의 현재 요청 옵션은 `reasoning.effort=none`, `max_output_tokens=1024`,
`store=false`이며 환경변수로 노출되지 않았습니다. 모델을 변경하면 지원 옵션도 확인합니다.

`artwork_to_record_ids`의 키는 Core가 확정한 `artwork_id`, 값은 KB의 `metadata.record_ids`에
사용할 ID 배열입니다. 뿔잔 한 작품의 예시는 `{"760_27001": ("760_27001",)}`입니다.
두 식별자가 같은 문자열이어도 매핑을 명시해야 합니다. 운영에서는 시나리오 11개로 제한하지 않고
팀에서 확정한 대상 카탈로그를 전달합니다. 이 매핑은 collection을 만들거나 데이터를 적재하지 않습니다.

## Core lifespan에 반영할 위치

[main.py](../apps/core/src/glance_core/main.py)의 `app.state.rag = FakeRag()`를
조립한 실제 인스턴스의 할당으로 교체합니다. 위 `open_rag()`를 구현했다면 lifespan 안에서
다음 블록으로 사용할 수 있습니다. `artwork_to_record_ids`는 확정한 카탈로그에서 준비한 매핑입니다.

```python
# 기존 lifespan 내부에 합치는 코드 조각입니다. lifespan 전체를 교체하는 예제가 아닙니다.
async with open_rag(artwork_to_record_ids) as rag:
    app.state.rag = rag
    yield
```

종료 순서는 **진행 중인 Core 턴 취소·완료 대기 → RAG context manager 종료**입니다.
기존 세션·Voice·Vision·실험실의 정리 코드도 유지해야 합니다. 비동기 context manager가
빠져나갈 때 공유 HTTP 클라이언트의 `aclose()`가 호출됩니다.
`RagService` 자체에는 `aclose()`가 없으며, 이를 조립한 쪽이 클라이언트 수명을 소유합니다.
한 턴의 취소 때문에 앱 전체의 공유 클라이언트를 닫지 않습니다.

앱 수명 전체에서 context manager를 유지해야 합니다. 서비스 객체를 만든 직후 블록을
빠져나와 닫힌 클라이언트를 `app.state.rag`에 남기지 않도록 합니다.
생성 실패 시 기동을 실패시킬지, 준비되지 않은 상태로 HTTP를 유지할지는 Core의 운영 정책으로 정합니다.
실패를 숨기고 `FakeRag`로 자동 대체하지 않으며 `/api/health`의 RAG 표시와 `/api/ready`도
실제 준비 상태에 맞춰 반영합니다.

## 호출·history·취소 계약

```python
def stream_answer(
    context: common_pb2.TurnContext,
    question: str,
) -> AsyncIterator[RagEvent]: ...
```

Core는 반환 스트림을 순회하며 `await stream_answer(...)`로 호출하지 않습니다.
현재 [voice_turn.py](../apps/core/src/glance_core/orchestration/voice_turn.py)는 이 계약으로
RAG 이벤트를 받아 신규 텍스트 조각을 TTS에 전달합니다. 인스턴스를 바꾸더라도 기본 호출 형태는 같습니다.

- `TurnContext`에는 Core가 발급·확정한 세션·요청·턴 ID, 작품과 문맥 버전, 언어, 이전 대화를 넣습니다.
- 현재 질문은 `question`에 별도로 전달하며 `recent_dialogue`에 중복으로 넣지 않습니다.
  문맥 사본을 만든 뒤 사용자 질문을 Core history에 추가하는 기존 순서를 유지합니다.
- `TextDelta.text`는 신규 조각입니다. 누적 완성 본문을 매번 다시 읽지 않습니다.
- `SourcesFound`는 검색 근거가 있을 때 텍스트보다 먼저 전달합니다. 현재 Core의 `text_deltas()`는
  출처 이벤트를 무시하므로, Web 출처 표시가 필요하면 별도 전달 경로를 연결합니다.
- `InsufficientEvidence`는 계약에 남아 있지만 현재 `RagService`의 정상 경로에서는 발생시키지 않습니다.
  근거 부족·작품 미확정·매핑 누락 안내도 생성한 `TextDelta`로 전달합니다.
- 빈 질문은 모델·검색 호출 없이 끝납니다. 미확정·미매핑 작품에서는 검색을 하지 않으며
  안내 생성은 가능합니다. Core는 UNKNOWN 작품으로 새 사실 해설을 시작하지 않도록 문맥을 관리합니다.
- `CancelledError`는 공통 RAG에서 전파합니다. Core는 작업을 취소하고 완료를 기다리며,
  소비를 조기에 끝내면 `contextlib.aclosing()` 등으로 반환 스트림을 닫습니다.
  취소된 턴의 늦은 결과 폐기와 history 갱신 여부는 Core가 결정합니다.

세션·작품 전환·자동 해설 시작·재방문·history 저장 정책은 Core 담당입니다.
랩의 `LabLimits`, 별도 세션·순번·NDJSON 이벤트는 정식 `/ws/session`의 계약이 아닙니다.
랩의 제한이나 프리셋도 정식 `RagService` 인스턴스에 자동 적용되지 않습니다.

## 실험실 연결 유지와 검증 범위

현재 `main.py`의 `[RAG 실험실]` 부분은 `app.state.rag_lab`과 랩 라우터의 수명을 관리합니다.
정식 `app.state.rag`와 별개이므로 운영 연결 시 서로 대입하지 않습니다.
현재는 실험실이 항상 등록되며, 운영에서 노출 여부를 설정으로 선택하는 기능은 아직 없습니다.

실제 공급자 연결과 11개 작품·33턴의 랩 API 실행은 확인했습니다.
실행 방법과 범위는 [RAG 테스트 안내](../apps/core/src/glance_core/rag/tests/README.md)를 따릅니다.
정식 `FakeRag` 교체 후에는 유효한 작품 문맥에서 STT → 실제 RAG → TTS, 후속 질문의 history,
사용자 끼어들기·작품 전환·오류 처리를 Core와 함께 확인해야 합니다.
실험실의 연결 성공을 정식 음성·카메라 E2E 완료로 해석하지 않습니다.
