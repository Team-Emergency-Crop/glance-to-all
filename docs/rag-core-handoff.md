# RAG–Core 연동

Core가 실제 검색·생성 인스턴스를 생성하고 종료하기 위한 안내입니다.
현재 Core는 공개 `open_rag()`를 lifespan에서 열어 사용합니다. 검색 방식은 Dense/BM25/Hybrid를
선택하며 실제 BM25에는 Qdrant 1.20 색인과 Kiwi 계약이 필요합니다.

## 현재 연결 상태

| 경로 | 현재 사용하는 구현 |
| --- | --- |
| `/ws/session` → 음성 턴 | `open_rag()`의 실제 RAG. 초기화 실패 시 `app.state.rag=None` |
| `/api/rag-lab/*` → 실험실 | `app.state.rag_lab`이 실제 어댑터와 `RagService`를 조립 |
| 공통 RAG | `open_rag()`로 설정에 따른 인스턴스 생성·종료. `adapters.py`와 `RagService`를 조립 |

실험실의 `LabRuntime`에는 13개 시나리오 매핑, 실험 프리셋, 별도 메모리 세션과 화면용
관찰 정보가 있습니다. 정식 Core의 `app.state.rag`에 `LabRuntime`을 넣거나
`lab/runtime.py`의 비공개 `_make_service()`를 운영 진입점으로 사용하지 않습니다.
Core는 `glance_core.rag`의 `open_rag()`를 가져와 사용합니다. 실험실은 같은 공통
`build_rag_service()`에 실행별 설정·관찰자를 전달하므로 실제 어댑터 조립 코드를 공유합니다.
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
| `RAG_QDRANT_COLLECTION` | `glance_text_hybrid_v4` | 미리 적재한 컬렉션 이름입니다. 검색 방식에 맞는 Dense/BM25 계약이 필요합니다. |
| `RAG_QDRANT_API_KEY` | 빈 문자열 | 인증을 사용하는 Qdrant 서버에서만 필요합니다. 현재 로컬 구성은 비워 둡니다. |
| `RAG_EMBEDDING_MODEL` | `text-embedding-3-small` | 질의 임베딩 모델. 문서 색인의 모델과 같아야 합니다. |
| `RAG_EMBEDDING_DIMENSIONS` | `1536` | 질의·문서 벡터 차원과 collection 설정이 같아야 합니다. |
| `RAG_EMBEDDING_API_KEY` | 빈 문자열 | 질의 임베딩에 사용할 OpenAI 키입니다. `open_rag()`에서 필수입니다. |
| `RAG_LLM_MODEL` | `gpt-6-luna` | 답변 생성 모델입니다. |
| `RAG_GENERATION_PROMPT_CACHE` | Luna에서 켬 | 실제 답변 생성의 고정 지침 전체를 첫 developer 메시지의 30분 명시적 캐시 경계에 둡니다. 다른 모델은 지원 여부에 따라 `true`로 켤 수 있고, `false`는 기존 API 기본 캐싱 방식을 사용합니다. |
| `RAG_GENERATION_PREWARM` | `false` | `true`이면 `open_rag()` 기동마다 기존 생성 등급으로 고정 few-shot 프롬프트를 한 번 예열합니다. 예열 요청에는 캐시 쓰기 비용이 발생할 수 있습니다. 예열 실패 시 경고를 남기고 일반 답변을 제공합니다. |
| `RAG_GENERATION_SERVICE_TIER` | 빈 문자열 | Core와 RAG 실험실의 답변 생성 요청에 적용합니다. `fast`는 Fast 요금, `default`는 표준 요금으로 요청합니다. 빈 값은 요청 필드를 생략해 API 프로젝트 설정을 따릅니다. 질의 재작성은 별도 요청입니다. |
| `RAG_LLM_API_KEY` | 빈 문자열 | 답변 생성·질의 재작성용 OpenAI 키입니다. |
| `RAG_REWRITE_MODEL` | `gpt-6-luna` | Core·실험실에서 재작성을 켰을 때 사용할 모델입니다. 키는 `RAG_LLM_API_KEY`를 공유합니다. |
| `RAG_REWRITE_SERVICE_TIER` | `fast` | Core·RAG 실험실·검색 평가에서 실제 질의 재작성 요청에 적용합니다. 표준 요금과 지연을 비교하려면 `default`, API 프로젝트 설정을 따르려면 빈 값을 지정합니다. |
| `RAG_DECISION_MODEL` | `jev-1.14.0` | Core·실험실의 조건부 검색·재작성 판단 모델입니다. |
| `RAG_DECISION_API_KEY` | 빈 문자열 | 검색 정책 또는 재작성 정책 중 하나라도 `conditional`이면 필요한 TypeSafe 키입니다. |
| `RAG_TIMEOUT_SECONDS` | `30` | 외부 단계 호출·다음 생성 delta 대기의 제한 시간입니다. 턴 전체 제한 시간은 아닙니다. |

`OPENAI_API_KEY`, `TYPESAFE_API_KEY`, `GEMINI_API_KEY`를 RAG 키의 대체값으로 자동 사용하지 않습니다.
같은 OpenAI 키를 임베딩·생성에 사용하려면 두 `RAG_*_API_KEY` 변수에 각각 명시합니다.
`RAG_SMOKE_REUSE_LLM_KEY`는 테스트 전용 옵션이며 공통 어댑터에는 적용되지 않습니다.
키는 개인 `.env`나 서버 환경에서 관리하고 로그·클라이언트 응답·공유 문서에 넣지 않습니다.

### 실행 정책

| 이름 | 기본값 | 의미 |
| --- | --- | --- |
| `RAG_RETRIEVAL_POLICY` | `conditional` | `always` 항상 검색 / `conditional` Jev가 필요하다고 판단할 때 검색 |
| `RAG_REWRITE_MODE` | `conditional` | `off` 원질의 / `always` 항상 재작성 / `conditional` Jev가 필요하다고 판단할 때 재작성 |
| `RAG_RETRIEVAL_MODE` | `hybrid` | `dense` / `bm25` / `hybrid`. BM25에는 1.20 full-text 색인과 Kiwi 계약이 필요합니다. |
| `RAG_DENSE_CANDIDATES` | `20` | Dense 검색 후보 수입니다. |
| `RAG_FINAL_K` | `10` | Core가 고정 작품 설명과 함께 생성기에 전달할 추가 검색 근거의 최대 개수입니다. |
| `RAG_MIN_DECISION_CONFIDENCE` | `0.7` | 조건부 작업의 생략을 허용할 최소 confidence입니다. 검색·재작성에 각각 적용하며 정답 확률은 아닙니다. |
| `RAG_RERANK_ENABLED` | `true`(독립 검색기) | 독립 검색기 설정. Core 답변 경로의 `from_answer_env()`는 `false`를 사용하며, 답변 턴의 재정렬은 `stream_answer(..., rerank_enabled=True)`로 선택합니다. |

Core용 `open_rag()`는 실험실과 같은 공통 workflow를 사용하며, 환경변수로 검색·재작성 정책을 선택합니다.
검색 방식은 Dense/BM25/Hybrid를 지원합니다. 아래는 기본 설정이며 BM25·Hybrid를 사용하려면
준비한 컬렉션과 `RAG_RETRIEVAL_MODE`를 함께 선택합니다. 기본 Hybrid에는 BM25 색인이 필요하며, Dense만 사용할 때는 `dense`로 지정합니다.

```dotenv
RAG_RETRIEVAL_POLICY=conditional
RAG_REWRITE_MODE=conditional
RAG_RETRIEVAL_MODE=hybrid
RAG_QDRANT_COLLECTION=glance_text_hybrid_v4
RAG_FINAL_K=10
RAG_RERANK_ENABLED=false
```

기본 정책에는 `RAG_DECISION_API_KEY`가 필요합니다. 개인 `.env` 또는 배포 환경변수에
`always`/`off` 등이 명시되어 있으면 코드 기본값보다 그 설정이 우선합니다.

Core에서도 실험실의 조건부 질의응답 workflow를 사용하려면 다음과 같이 설정하고
`RAG_DECISION_API_KEY`를 제공합니다. Hybrid에는 준비된 컬렉션과 임베딩·생성 키도 필요합니다.

```dotenv
RAG_RETRIEVAL_POLICY=conditional
RAG_REWRITE_MODE=conditional
RAG_RETRIEVAL_MODE=hybrid
RAG_QDRANT_COLLECTION=glance_text_hybrid_v4
```

Jev는 검색·재작성 여부를 한 번에 판단합니다. 검색을 생략하면 전시실 조회·임베딩·검색·재작성도
생략하고 원래 질문·문맥·이력으로 답변합니다. 항상 검색·항상 재작성 조합은 Jev 없이
`RAG_REWRITE_MODEL`을 호출하며, 재작성은 `RAG_LLM_API_KEY`를 공유합니다. Core 호출부 변경은 필요 없습니다.
이 설정은 자동 해설과 후속 질의응답에 공통 적용되며, 재작성된 질문은 검색에만 사용하고
생성기는 원래 질문·이력을 받습니다. 일반 관람에서 검색하는 턴마다 Core RAG는 현재 턴의 작품에 매핑된
`exhibit:{record_id}:description` 청크를 고정 근거로 제공합니다. Dense·BM25·Hybrid는 이 청크를 제외하고
소장품 설명·배경 지식 등을 추가로 검색합니다. 답변의 출처에는 고정 설명과 추가 검색 근거가 함께 들어갑니다.
검색 생략 또는 사전 해설 적중 시에는 고정 설명도 조회하지 않습니다.
실험실에서 일반 관람과 같은 근거 구성을 비교하려면 **현재 작품 설명 고정**을 켭니다.
실험실의 자동 해설은 `is_auto_commentary=True`로 사전 문안을 먼저 사용하며, 미적중 시 작품명을 넣은
질문과 `always/off` 프리셋으로 돌아갑니다. Core 자동 해설의 입력 문구·정책까지 자동으로 같아지는 것은
아닙니다. 세션·턴·자동 해설 시작과 이력 저장은 Core가 소유합니다.
기동 시 키·컬렉션을 검사하고 설정에 따라 답변 프롬프트를 예열합니다. 판단·재작성 모델은 실제 턴에서 호출합니다.

실험실은 검색 방식, 판단·재작성 프리셋, Cohere 재정렬을 실행별로 선택합니다.
조건부 프리셋에는 `RAG_DECISION_API_KEY`가 필요하며, 두 판단에 Jev 한 번의 결과를 공유합니다.
조건부 작업은 Jev가 불필요(`false`)하다고 판단하고 해당 confidence가 기준값 이상일 때만 생략합니다.
필요(`true`) 판단 또는 낮은 confidence의 false는 실행하며, 두 confidence는 합치지 않고 각각 적용합니다.
확신 있게 검색을 생략하면 재작성도 생략합니다. 고정 `always`/`off` 설정은 우선합니다.
복구 가능한 Jev 판단 오류에서는 검색하고 재작성 모드가 `off`가 아니면 재작성도 시도합니다.
검색·재작성·생성 자체의 실패와 취소를 정상적인 근거 부족으로 바꾸지는 않습니다.

`RAG_BM25_CANDIDATES`(20), `RAG_RRF_K`(2), `RAG_BM25_FIELD`(`bm25_text`),
`RAG_BM25_K1`(1.2), `RAG_BM25_B`(0.75)로 검색·결합을 설정합니다.
BM25 검색 자체에는 임베딩 API 키가 필요하지 않으며, 답변 생성에는 LLM 키가 필요합니다.
답변 재정렬은 `rag.stream_answer(context, question, rerank_enabled=True)`로 턴마다 선택합니다. 기본값은 `False`이며 현재 Core 음성 턴은 이를 생략합니다.
`open_rag()`는 `rerank_enabled` 인자를 받지 않습니다. 재정렬을 실제 호출하려면 `RAG_RERANKER_API_KEY`가 필요하며 `RAG_RERANKER_MODEL`이 비어 있으면 `rerank-v5.0-fast`를 사용합니다.
사전 해설 적중이나 검색 생략·빈 후보에서는 Cohere 호출을 건너뜁니다.
폐기된 `RAG_ROUTING_MODE`, `RAG_REWRITE_DECIDER`가 환경에 있으면 빈 값이어도 설정 오류가 납니다.

## 실제 RAG 인스턴스 생성·종료

[rag/runtime.py](../apps/core/src/glance_core/rag/runtime.py)의 `open_rag()`가
환경 설정·필수 키·작품 매핑 검증, HTTP 클라이언트 생성, 기존 Qdrant collection의
모델·차원·거리 계약 검사와 `RagService` 조립을 담당합니다. Core에서 어댑터를 직접 조립할 필요가 없습니다.

```python
from contextlib import aclosing

from glance_core.rag import open_rag

# context와 question은 Core가 준비한 TurnContext와 현재 질문입니다.
async with open_rag({"760_27001": ("760_27001",)}) as rag:
    async with aclosing(rag.stream_answer(context, question)) as stream:
        async for event in stream:
            ...  # Core의 기존 RAG 이벤트 소비 코드
```

위 코드는 생성·호출·종료 순서를 보여줍니다. 앱에서는 아래 lifespan처럼 인스턴스를
기동 시 한 번 만들고 여러 턴에서 재사용합니다. `open_rag()`는 `await`로 호출하지 않고
`async with`로 진입합니다. 설정을 직접 준비했다면 `open_rag(mapping, settings=settings)`로
`RagSettings`를 전달할 수도 있습니다. import만으로 설정을 읽거나 외부 연결을 만들지는 않습니다.

필수 키·매핑 오류는 외부 요청 전에 거절합니다. 초기화 실패·사용 중 예외·취소 시에도
소유한 클라이언트를 정리하고 예외를 전파합니다. 시작 시 기존 collection을 조회합니다.
OpenAI 생성 어댑터의 현재 요청 옵션은 `reasoning.effort=none`, `max_output_tokens=1024`,
`store=false`이며 환경변수로 노출되지 않았습니다. 모델을 변경하면 지원 옵션도 확인합니다.

`artwork_to_record_ids`의 키는 Core가 확정한 `artwork_id`, 값은 KB의 `metadata.record_ids`에
사용할 ID 배열입니다. 뿔잔 한 작품의 예시는 `{"760_27001": ("760_27001",)}`입니다.
두 식별자가 같은 문자열이어도 매핑을 명시해야 합니다. 운영에서는 실험실 시나리오 목록으로 제한하지 않고
팀에서 확정한 대상 카탈로그를 전달합니다. 이 매핑은 collection을 만들거나 데이터를 적재하지 않습니다.

검색할 때 RAG가 해당 ID의 `doc_type=exhibit` 자료에서 전시관·전시실을 조회하고,
같은 위치의 청크를 Dense·BM25·Hybrid 공통 후보로 사용합니다. 매핑 값은 계속 현재 작품의
KB ID이며 같은 방의 다른 작품 ID를 추가할 필요는 없습니다. 위치 누락·불일치는 검색 오류로
전파합니다. Core의 입력·출력 계약과 세션·취소 정책은 유지됩니다. 생성기에는 다른 작품의
자료임을 구분할 수 있도록 근거 소속과 위치를 함께 전달합니다.

## Core lifespan에 반영할 위치

[main.py](../apps/core/src/glance_core/main.py)는 `AsyncExitStack`으로 `open_rag()`의 앱 수명을 관리합니다.
아래는 같은 수명 원칙을 보여 주는 코드 조각입니다. `artwork_to_record_ids`는 확정한 카탈로그의 매핑입니다.

```python
# 기존 lifespan 내부에 합치는 코드 조각입니다. lifespan 전체를 교체하는 예제가 아닙니다.
from glance_core.rag import open_rag

async with open_rag(artwork_to_record_ids) as rag:
    app.state.rag = rag
    yield
```

종료 순서는 **진행 중인 Core 턴 취소·완료 대기 → RAG context manager 종료**입니다.
실제 통합 시 `yield`를 `try/finally`로 감싸고, `finally` 안에서 활성 턴 정리를 완료합니다.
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

아래는 Core의 `RagAnswerer` 계약과 음성 턴 호출부가 사용하는 형태입니다.
RAG 구현체는 여기에 턴별 `rerank_enabled`, `include_display_summary` 선택 인자를 추가로 제공합니다.

```python
def stream_answer(
    context: common_pb2.TurnContext,
    question: str,
    *,
    is_auto_commentary: bool = False,
) -> AsyncIterator[RagEvent]: ...
```

Core는 반환 스트림을 순회하며 `await stream_answer(...)`로 호출하지 않습니다.
[voice_turn.py](../apps/core/src/glance_core/orchestration/voice_turn.py)의 `run_auto_turn()`은
`_answer()`를 통해 `rag.stream_answer(..., is_auto_commentary=True)`를 호출합니다.
사용자 질문은 `False`이며, 질문 문자열이 같은지는 플래그 선택 기준이 아닙니다.
[RagAnswerer](../apps/core/src/glance_core/orchestration/rag_port.py)와 테스트 대역도 이 keyword를 받습니다.
이 인자는 Core 내부 Python 계약이며 `.proto`·WebSocket 변경을 요구하지 않습니다.
RAG 실험실은 `kind=intro`에만 `True`를 전달합니다.

`True` 요청은 RAG 패키지의 `auto_commentaries.jsonl`에서 작품·언어와 현재 KB 매핑이 맞는 문안을
찾으면 출처와 `TextDelta`로 바로 반환합니다. 16점의 `ko-KR` 문안이 있고 `760_29938`은 KB 근거가 없어
제외했습니다. 미적중은 기존 실시간 RAG로 돌아가며 해당 경로의 오류·취소 정책을 유지합니다.
정상적인 기존 호출은 파일을 읽지 않고, 첫 유효한 자동 해설 호출부터 자료를 읽어 재사용합니다.
기동 시 DB·키 요구와 TTS 경로는 그대로이며, 사전 해설도 기존 history·취소·재생 경로로 소비합니다.
자료 형식·버전·관찰 이벤트는 [RAG 안내](../apps/core/src/glance_core/rag/README.md#사전-자동-해설)를 참고합니다.

- `TurnContext`에는 Core가 발급·확정한 세션·요청·턴 ID, 작품과 문맥 버전, 언어, 이전 대화를 넣습니다.
- 현재 질문은 `question`에 별도로 전달하며 `recent_dialogue`에 중복으로 넣지 않습니다.
  문맥 사본을 만든 뒤 사용자 질문을 Core history에 추가하는 기존 순서를 유지합니다.
- `TextDelta.text`는 신규 조각입니다. 누적 완성 본문을 매번 다시 읽지 않습니다.
- `SourcesFound`는 검색 또는 사전 문안의 작성 근거가 있을 때 텍스트보다 먼저 전달합니다.
  현재 Core의 `text_deltas()`는 출처를 턴 기록에 전달하며 음성 본문에는 넣지 않습니다.
- `InsufficientEvidence`는 계약에 남아 있지만 현재 `RagService`의 정상 경로에서는 발생시키지 않습니다.
  근거 부족·매핑 누락 안내는 생성한 `TextDelta`로 전달합니다.
- 검색이 필요한데 작품이 미확정이면 답변을 생성하지 않고 `ArtworkIdentificationRequired`를 전달합니다.
  Core는 고정 안내 "식별할 수 없습니다."를 TTS로 보내고 `turn_end`로 끝내며, 안내는 history에 넣지 않습니다.
- 빈 질문은 모델·검색 호출 없이 끝납니다. 미확정·미매핑 작품에서는 검색을 하지 않습니다.
  Core는 UNKNOWN 작품으로 새 사실 해설을 시작하지 않도록 문맥을 관리합니다.
- `CancelledError`는 공통 RAG에서 전파합니다. Core는 작업을 취소하고 완료를 기다리며,
  소비를 조기에 끝내면 `contextlib.aclosing()` 등으로 반환 스트림을 닫습니다.
  취소된 턴의 늦은 결과 폐기와 history 갱신 여부는 Core가 결정합니다.

세션·작품 전환·자동 해설 시작·재방문·history 저장 정책은 Core 담당입니다.
랩의 `LabLimits`, 별도 세션·순번·NDJSON 이벤트는 정식 `/ws/session`의 계약이 아닙니다.
랩의 제한이나 프리셋도 정식 `RagService` 인스턴스에 자동 적용되지 않습니다.

## 실험실과 공통 조립 함수

`rag/runtime.py`의 `build_rag_service(settings, client=..., artwork_to_record_ids=..., observer=...)`는
이미 열린 클라이언트를 받아 같은 어댑터를 조립합니다. `open_rag()`와 실험실 모두 이 함수를 사용합니다.
이 함수는 네트워크 호출·collection 검사·클라이언트 종료를 하지 않습니다. 직접 사용하는 쪽이
실행 전 collection 검사를 수행하고 클라이언트 수명을 관리해야 합니다.

공통 조립 함수는 Dense/BM25/Hybrid 검색 후 선택적으로 주입한 재정렬 어댑터를 적용합니다.
검색·재작성 중 조건부 정책이 하나라도 있으면 Jev 키가 필요합니다.
항상 검색·항상 재작성 조합은 Jev 없이 생성 모델을 사용합니다.
실험실은 관찰자를 실행마다 새로 전달하고 세션·history·제한·취소를 `lab/`에서 관리합니다.
Core에서는 공통 함수를 직접 조합할 필요 없이 `open_rag()`를 사용하면 됩니다.

## 실험실 연결 유지와 검증 범위

현재 `main.py`의 `[RAG 실험실]` 부분은 `app.state.rag_lab`과 랩 라우터의 수명을 관리합니다.
정식 `app.state.rag`와 별개이므로 운영 연결 시 서로 대입하지 않습니다.
현재는 실험실이 항상 등록되며, 운영에서 노출 여부를 설정으로 선택하는 기능은 아직 없습니다.

공통 runtime 도입 후 RAG 테스트 118개 중 113개가 통과했고, 실제 연결 선택 테스트 5개는 skip했습니다.
별도로 공개 `open_rag()`에 뿔잔의 작품 문맥·질문을 전달해 실제 검색과 답변 생성,
`SourcesFound`·`TextDelta`의 정상 반환을 확인했습니다. 기존 collection의 임시 복사본을 사용했고,
테스트용 Qdrant는 종료했습니다. 기존 실험실 구현에서는 11개 작품·33턴의 랩 API 실행도 확인했습니다.
실행 방법과 범위는 [RAG 테스트 안내](../apps/core/src/glance_core/rag/tests/README.md)를 따릅니다.
정식 음성 경로에서는 유효한 작품 문맥에서 STT → 실제 RAG → TTS, 후속 질문의 history,
사용자 끼어들기·작품 전환·오류 처리를 Core와 함께 확인해야 합니다.
실험실의 연결 성공을 정식 음성·카메라 E2E 완료로 해석하지 않습니다.
