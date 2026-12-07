# Core 내부 RAG Module

작품 문맥·질문·history를 받아 조건부 검색·질의 재작성의 필요 여부를 공통 판단자 Jev로 판단합니다.
검색이 필요하면 Query Rewriting(Optional) → Retrieval → Reranking(Optional)을 수행하고,
실시간 텍스트 답변은 공통 LLM 생성기가 작성합니다. 검색이 필요하지만 작품이 미확정이면 Core에 식별 필요 신호를 보냅니다.
Qdrant·Embedding·Jev·Luna는 `adapters.py`의 비동기 HTTP 어댑터로 연결합니다.
Core RAG 인스턴스는 `open_rag()`가 생성·종료하고, 실험실도 공통 조립 함수를 재사용합니다.
`stream_answer(..., is_auto_commentary=True)`는 작품·언어가 일치하는 사전 해설을 먼저 사용합니다.
Core는 자동 해설 턴에만 이 플래그를 켭니다.
실험실은 자동 해설(`kind=intro`)에만 `True`를 전달하고 일반 질문은 실시간 RAG를 사용합니다.
BM25는 Kiwi 토큰화와 Qdrant 1.20의 영속 full-text 색인으로 연결합니다. Hybrid는 기존 RRF로
Dense·BM25 결과를 결합합니다. 실험실에서는 실행별로 Cohere 재정렬을 선택할 수 있습니다.
[RAG 실험실](lab/README.md)은 같은 서비스를 기존 Web·Core에서 호출하고 단계별 실제 입력·결과를 표시합니다.

## Core와의 계약

아래는 `open_rag()`가 반환하는 RAG 구현체의 호출 형태입니다. Core의 기존 음성 턴은
자동 해설 여부만 전달하므로 기본값으로 재정렬을 생략합니다.

```python
def stream_answer(
    context: common_pb2.TurnContext,
    question: str,
    *,
    is_auto_commentary: bool = False,
    rerank_enabled: bool = False,
    include_display_summary: bool = False,
) -> AsyncIterator[RagEvent]: ...
```

- Core는 `await stream_answer(...)`가 아니라 반환된 이벤트 스트림을 순회합니다.
- `question`은 현재 질문, `context.recent_dialogue`는 이전 대화입니다.
- 입력 protobuf를 수정하지 않고 불변 `RagRequest`로 복사합니다. RAG는 세션·작품·턴 상태를 소유하지 않습니다.
- `ArtworkIdentificationRequired`는 검색이 필요하나 작품 ID가 비었거나 `UNKNOWN`인 경우의 이벤트입니다.
  `glance_core.rag`에서 import할 수 있으며 RAG는 이 이벤트 한 건으로 턴의 스트림을 종료합니다.
  화면 요약을 요청한 경우에도 동일합니다. 이 분기에서는 재작성·KB 검색·답변 생성을 생략합니다.
  조건부 정책의 Jev 판단은 앞서 수행되며, 검색 생략으로 판단한 이력 요약은 평소처럼 생성합니다.
  `retrieval_policy=always`이면 작품 미확정 상태의 비어 있지 않은 질문은 모두 식별 필요 경로로 갑니다.
- 이벤트 클래스는 Core 계약(`orchestration/rag_port.py`)에 있습니다. Core는 현재 질문 턴에서
  `UNKNOWN_ARTWORK_MESSAGE`를 한 번 TTS로 전달하고 `turn_end`로 정상 종료합니다.
  안내 문구는 대화 history에 넣지 않으며 사용자 질문은 남습니다. RAG 실험실은 이 신호를 아직 처리하지 않습니다.
- 텍스트와 출처는 Core 계약의 `TextDelta`, `SourcesFound`를 사용합니다.
  화면을 요청하는 호출자는 RAG 패키지의 `from glance_core.rag import DisplaySummary`로 화면 이벤트를 구분합니다.
- `include_display_summary=True`이면 화면용 `DisplaySummary(title, summary)`를 턴당 최대 한 번 보냅니다.
  제목은 현재 작품명이며 누락된 경우 `None`입니다. 실시간 답변은 추가 모델 호출 없이 첫 문장을 사용합니다.
  한국어는 공백 포함 20~30자를 목표로 하며 길이 때문에 문장을 자르지 않습니다. 줄바꿈은 클라이언트가 결정합니다.
  음성 delta는 도착하는 대로 전달되며 화면 이벤트 뒤에도 이어질 수 있습니다.
- `TextDelta.text`는 새로 생성된 조각입니다. 완성된 누적 본문을 반복하지 않습니다.
- `SourcesFound.sources`는 기존 `list[str]` 계약에 맞춰 출처명·제목·선택 URL·문서/청크 ID를 담습니다.
  실시간 검색 근거 또는 사전 해설의 작성 근거가 있을 때 텍스트보다 먼저 반환합니다.
  검색 생략·근거 없음·검색 불가에는 반환하지 않습니다. 이는 근거 목록이며 문장별 인용 판정은 아닙니다.
  현재 Core의 `text_deltas()`는 출처를 턴 기록 콜백에 전달하며 음성 본문에는 넣지 않습니다.
  RAG 실험실은 별도 HTTP 스트림으로 출처와 실제 검색 근거를 표시합니다.
- `InsufficientEvidence` 타입은 기존 계약과의 호환성을 위해 export를 유지하지만, 이 서비스의
  정상 응답에서는 발생시키지 않습니다. Core가 이 이벤트를 고정 안내문으로 대체하고 종료하기 때문입니다.
  빈 검색 결과와 미매핑 작품에 대한 안내는 공통 LLM이 생성한 `TextDelta`로 전달합니다.
- 빈 질문은 모델/검색 호출 없이 종료합니다. 이는 Core가 빈 STT를 건너뛰는 정책과 일치합니다.
- `CancelledError`는 전파합니다. 검색·임베딩·재작성·생성 오류를 근거 부족으로 바꾸지 않습니다.

자동 해설 시작·재방문·재생 중단은 Core 담당입니다. Core는 확정 문맥과 고정 해설 질문을
`is_auto_commentary=True`로 전달합니다. 외부 WebSocket에서는 기존 `turn_start(trigger=auto_commentary)`와 WAV 출력을 사용합니다.

### 사전 자동 해설

[auto_commentaries.jsonl](auto_commentaries.jsonl)은 KB 근거가 있는 카탈로그 16점의 한국어 소개문입니다.
각 행은 `schema_version`, `artwork_id`, `language`, `intro_version`, `text`, `sources`, `kb_version`을 담습니다.
선택 필드 `display_summary`는 같은 근거로 편집한 화면용 한 문장입니다. 이 필드가 없는 이전 문안은 음성과 출처만 반환합니다.
`sources`에는 작성에 사용한 청크의 ID·부모 문서 ID·제목·출처·선택 URL·`record_ids`·본문 해시를 보존합니다.
작품·언어당 활성 문안 하나만 허용하며, `intro_version`은 해당 문안의 버전입니다.
컬렉션을 새로 만들면서 인용 청크가 바뀐 작품은 `sources_by_collection`에 해당 컬렉션의
`sources`와 `kb_version`을 기록합니다. 아테나/미네르바는 v4에서 갱신한 전시 설명을 인용하며
이전 컬렉션에서는 원래 출처를 사용합니다.
이 초판은 기존 KB 본문·제목을 대조해 작성한 편집 문안으로, 별도 모델 API 생성이나 음성 검증 완료본은 아닙니다.
`preparation`, `prepared_on`에 작성 방식을 기록하고, 사용하지 않은 `generation_model`·`prompt_sha256`은 `null`입니다.
촉각 전시물 2점은 원작과 현재 전시물을 구분합니다. 자료가 없는 새모양 토기 `760_29938`은 포함하지 않습니다.

```python
# Core가 자동 해설을 시작할 때 명시적으로 전달할 인자입니다.
stream = rag.stream_answer(context, question, is_auto_commentary=True)
```

- 기본 호출·명시적인 `False`는 저장 파일을 읽지 않고 기존 RAG를 실행합니다. 질문 문구·history로 자동 여부를 추정하지 않습니다.
- `True`이면 현재 작품의 명시적 KB 매핑을 확인하고 작품 ID·언어가 같은 문안을 조회합니다.
  적중하면 `SourcesFound`와 소개문 전체를 담은 `TextDelta`를 보내고, 화면 요약 요청 시 저장된 `DisplaySummary`를 이어 보냅니다. 외부 모델 호출은 없습니다.
  기존 Voice 구절 분리기를 그대로 사용할 수 있습니다. Core의 history·턴·취소 상태는 RAG가 변경하지 않습니다.
- 미준비 작품·언어 불일치·KB 매핑 변경은 기존 실시간 RAG로 돌아갑니다. UNKNOWN·미확정·미매핑 작품은 캐시를 제공하지 않고 기존 안내 경로를 유지합니다.
  따라서 `760_29938`의 원래 KB 누락 오류를 해결하는 기능은 아닙니다. 자료 부족·오류 답변을 파일에 자동 저장하지도 않습니다.
- 첫 유효한 자동 해설 요청에서 패키지 자료를 읽고 불변 저장소를 재사용합니다. 작업 디렉터리에 의존하지 않으며 파일 갱신은 앱 재시작 후 반영됩니다.
  손상된 JSONL·중복 작품/언어·빈 본문·출처 누락은 설정 오류로 전파합니다. 실제 KB 해시를 매 턴 재조회하지 않으므로 KB가 바뀌면 관련 문안을 검토하고 버전을 갱신해야 합니다.
- 선택적 관찰자에는 `auto_commentary` 이벤트로 `hit`/`miss`, 문안 버전 또는 fallback 사유를 전달합니다.
  적중 시 출처는 **사전 문안 작성 당시 근거**이며 이번 턴의 검색 실행으로 기록하지 않습니다.
- Core의 `run_auto_turn()`은 자동 해설 플래그를 전달합니다.
  랩은 `kind=intro`에만 `True`를 전달해 사전 해설을 사용하고 실제 반환한 본문을 assistant history에 남깁니다.
  일반 질문은 `False`이며 실시간 RAG를 사용합니다. 랩의 키·DB 준비 조건과 실행 전 collection 확인은 유지됩니다.
- `open_rag()`의 필수 키·기동 시 Qdrant 검사와 TTS 호출은 유지합니다. 캐시 적중 턴의 검색·생성 생략이 외부 서비스 없이 기동하거나 오디오까지 캐시한다는 뜻은 아닙니다.

저장소·서비스 검사는 `tests/test_auto_commentary.py`, 공통 runtime 연결 검사는 `tests/test_runtime.py`에 있습니다.

```mermaid
flowchart TD
    A["Core 문맥 + 질문 + history"] --> B["실행 정책 적용 · 조건부 판단은 Jev 1회"]
    B -->|"필요 없음"| G["공통 생성 입력: 원질문 + 문맥 + history + 검색 상태 + 근거"]
    B -->|"필요"| C["작품·매핑 검증"]
    C -->|"검색 가능"| D["선택적 Query Rewriting"]
    D --> E["Retrieval + 선택적 Reranking"]
    E --> G
    C -->|"매핑 누락"| G
    C -->|"작품 미확정"| U["ArtworkIdentificationRequired → Core 안내"]
    G --> L["공통 LLM 생성기"]
    L --> T["TextDelta 스트림"]
```

## 파일 역할

| 파일 | 역할 |
| --- | --- |
| `config.py` | `RagSettings`, 검색·재작성 정책과 검색 방식 선택, 설정·조합 검증 |
| `schemas.py` | 불변 요청·대화·작업 판단·검색 범위·결과 상태·근거, 기존 Core 이벤트 재사용 |
| `interfaces.py` | 카탈로그·판단·재작성·검색·재정렬·텍스트 생성 어댑터 계약 |
| `retriever.py` | 명시적 작품 매핑, Dense/BM25/Hybrid, RRF, 선택적 reranking |
| `prompt.py` | 공통 답변 생성과 검색 질의 재작성의 두 프롬프트 문구 |
| `llm.py` | 전체 history·검색 상태·근거 조립, 주입한 TextModel 호출과 스트림 정리 |
| `service.py` | 검색·재작성 필요 여부 판단, 검색 결과 정리, 공통 생성·Core 이벤트 스트림 |
| `adapters.py` | Qdrant 조회와 임베딩·Jev·생성의 비동기 HTTP 호출, 오류·스트림 정리 |
| `runtime.py` | 공통 어댑터 조립과 Core RAG 인스턴스의 생성·종료, 시작 시 collection 검사 |
| `trace.py` | 실행별 선택적 관찰 콜백. 실제 판단 적용·검색·프롬프트의 사본 전달 |
| `lab/` | 실험용 HTTP API, 메모리 세션·history·취소와 시나리오 목록 |
| `tests/` | 외부 API 없이 사용하는 대역과 서비스·검색기 단위 테스트 |

`prompt.py`의 음성 출력 지침은 일반 해설과 관련 근거로 맥락을 보완하는 답변을
2~4개의 짧은 문장·한국어 공백 포함 약 100~200자로 유도합니다. `found`에서는 직접 확인되는 사실에 먼저 답하고,
질문 중 확인되지 않은 세부사항이 있으면 그 범위를 짚습니다. 관람객이 인물·신화·풍습·기법을 직접 물으면
그 주제를 설명하는 배경 자료를 우선하고, 현재 작품을 직접 물으면 작품별 근거로 답합니다.
근거 간 종합과 판단 이유를 드러내는 해석은 허용하되, 일반 배경을 개별 작품의 실제 사용 이력으로
바꾸거나 추정 표현을 붙여 근거 없는 신·인물·연대·장소·수치를 만들어서는 안 됩니다.
직전 설명의 단순 반복과 억지 보충을 피하고, 관련 근거가 없는 경우에는 짧게 안내합니다.
`empty`·`unavailable`·`not_requested`의 근거 사용 제한은 유지합니다.
이전 답변의 표현 변경은 새로운 맥락을 추가하지 않고 1~2문장·100자 이내로 유도합니다.
보완 설명이 필요 없는 단순 질문에는 더 짧게 답하며, 질문에 먼저 답하는 구어체 문단을 사용합니다.
목록·마크다운·JSON·출처 ID/URL과 불필요한 서론·마무리는 발화 본문에서 제외합니다.
이는 프롬프트상의 목표이며 코드가 강제하는 길이 제한은 아닙니다. 실제 모델의 길이 준수와
TTS 재생 시간은 Core 음성 경로와 실제 출력 기기에서 별도로 평가합니다. 일반 관람용 Core가 사용하는 `ANSWER_INSTRUCTIONS_FEW_SHOT`에는
AI Hub 전시 공연 도슨트 자료를 바탕으로 고미나루 설화와 이를 소재로 한 조각을 구분하는 문답,
화분에서 작가의 배움으로 관심이 옮겨가는 후속 질문, 수상 사실만 확인되는 복합 질문의 예시가 있습니다.

## RAG 내부 판단·생성 계약

Jev 어댑터의 `DecisionModel.decide(request)`는
`Decision(needs_retrieval, needs_rewrite, retrieval_confidence, rewrite_confidence)`를 반환합니다.
`needs_retrieval`은 새 사실을 답하거나 확인할 근거가 필요한지, `needs_rewrite`는 검색한다면
질의의 생략·지칭 대상을 보완할 필요가 있는지 나타냅니다. 이는 정답이 Knowledge Base에 존재한다는 판단이 아닙니다.
`RuleDecisionModel`과 키워드 기반 판단은 제거했습니다. 두 조건부 판단은 같은 Jev 결과를 공유하며,
텍스트 생성에 사용하는 질문·이력·근거는 아래 상태별로 구성합니다.

각 `conditional` 판단은 자체 confidence를 `RAG_MIN_DECISION_CONFIDENCE`와 비교합니다.
두 confidence의 최솟값으로 합치지 않습니다.

| 원래 판단 | 해당 confidence | 적용 |
| --- | --- | --- |
| 필요함(`true`) | 관계없음 | 실행 |
| 불필요함(`false`) | 기준값 이상 | 생략 |
| 불필요함(`false`) | 기준값 미만 | 실행 |

고정 `always`/`off` 설정은 우선하며, 검색을 생략하면 재작성도 생략합니다.

`RagService.stream_answer()`는 `RetrievalResult`를 받아 미확정 안내 신호를 반환하거나 답변 생성기를 호출합니다.
`llm.py`는 원질문·작품·언어·전체 `recent_dialogue`에 아래의 `retrieval` 상태와 `evidence`를
추가한 JSON을 답변 생성 지침과 함께 전달합니다. 일반 관람에서는 few-shot을 사용하고,
실험실에서는 실행별로 zero-shot(기본)과 few-shot을 선택합니다.

| `retrieval.status` | `evidence` | 생성 동작 |
| --- | --- | --- |
| `not_requested` | 빈 목록 | 인사·history 요약 등 요청 처리. 새 전시품 사실을 임의로 보충하지 않음 |
| `found` | 검색 근거 | 근거 기반 답변. 문서가 질문을 뒷받침하는지도 확인 |
| `empty` | 빈 목록 | 검색했지만 근거를 찾지 못했음을 LLM이 안내 |
| `unavailable` | 빈 목록 | 작품 미확정은 `ArtworkIdentificationRequired`로 종료. 작품의 KB 매핑 누락은 LLM이 안내 |

`unavailable`의 `retrieval.reason`은 `unconfirmed_artwork` 또는 `unmapped_artwork`입니다.
두 경우 모두 검색·재작성을 생략하고, 미매핑인 경우에만 자료 연결 부족 안내를 생성합니다.
다른 상태의 reason은 `null`입니다. 잘못된 상태/근거 조합은 `RetrievalResult`가 거절합니다.
DB/API 오류는 검색 결과 없음으로 바꾸지 않고 예외로 전파합니다.

`REPHRASE_INSTRUCTIONS`는 공통 `ANSWER_INSTRUCTIONS`에 통합했습니다.
검색용 질문을 만드는 `REWRITE_INSTRUCTIONS`는 별도로 유지하며, 재작성 결과는 사용자에게 읽지 않습니다.

## 설정과 독립 옵션

키와 실행 설정은 `apps/core/.env`, 공유 예시는 `apps/core/.env.example`의 RAG part에 둡니다.
`RagSettings.from_env()`는 이미 주입된 `RAG_*` 환경변수만 읽으며 `.env`를 직접 로드하지 않습니다.
OpenAI의 일반 `OPENAI_API_KEY`, TypeSafe의 일반 `TYPESAFE_API_KEY`를 자동으로 대신 읽지 않습니다.
공급자 어댑터에는 각각 `settings.llm_api_key`, `embedding_api_key`, `decision_api_key` 등을 명시적으로 전달합니다.
임베딩과 답변에 같은 OpenAI 키를 사용할 수 있지만 설정 이름은 분리합니다. 재작성은 답변 생성용 키를 공유합니다.
설정 객체 repr에는 비밀값이 포함되지 않습니다.

| 환경변수 | 기본값 | 동작 |
| --- | --- | --- |
| `RAG_RETRIEVAL_POLICY` | `conditional` | `always` 검색 사용 / `conditional` Jev의 검색 필요 여부 사용 |
| `RAG_REWRITE_MODE` | `conditional` | `off` 원질의 / `always` 검색 경로에서 재작성 / `conditional` 필요할 때만 |
| `RAG_RETRIEVAL_MODE` | `hybrid` | `dense` / `bm25` / `hybrid` |
| `RAG_SEARCH_SCOPE` | `room` | `room`: 현재 전시관·전시실 / `corpus`: 설정한 컬렉션 전체 |
| `RAG_RERANK_ENABLED` | `true`(독립 검색기), `false`(답변 설정) | `from_answer_env()`는 답변 설정에 `false`를 사용합니다. 답변 턴의 재정렬 여부는 `stream_answer()`에 전달합니다. |
| `RAG_DENSE_CANDIDATES`, `RAG_BM25_CANDIDATES` | 각 `20` | 검색기별 최대 후보 수 |
| `RAG_RERANK_CANDIDATES`, `RAG_FINAL_K` | `20`, `10` | 재정렬 후보 수와 최종 근거 수 |
| `RAG_RRF_K` | `2` | 0부터 시작하는 순위에 적용하는 RRF 상수 |
| `RAG_MIN_DECISION_CONFIDENCE` | `0.7` | 조건부 검색·재작성을 생략할 때 필요한 최소 confidence. 각각 독립 적용 |
| `RAG_BM25_FIELD` | `bm25_text` | Kiwi 토큰 문자열을 저장한 BM25 payload 필드 |
| `RAG_BM25_K1`, `RAG_BM25_B` | `1.2`, `0.75` | Qdrant TextQuery의 단어 빈도 포화·문서 길이 정규화 설정 |
| `RAG_MIN_DECISION_CONFIDENCE` | `0.7` | Jev 판단을 사용할 최소값. 평가로 조정할 시작값 |
| `RAG_TIMEOUT_SECONDS` | `30` | 외부 단계 호출·다음 delta 대기 제한 |

DB 주소·collection, 모델·차원·공급자별 키는 `.env.example`에 명시되어 있습니다.
이 값들은 어댑터 연결용 설정이며 설정만 바꿔 실제 SDK나 BM25 색인이 생기지는 않습니다.
Hybrid 결합은 현재 RRF만 구현했으며 DBSF·가중 결합은 후속 실험입니다.

`RAG_RETRIEVAL_POLICY`는 검색 **수행 여부**, `RAG_RETRIEVAL_MODE`는 검색 **방식**,
`RAG_SEARCH_SCOPE`는 검색 **대상 범위**입니다.
검색과 재작성 정책은 독립적이며, 조건부 정책이 하나라도 있으면 `DecisionModel.decide()`를 한 번 호출합니다.
검색을 생략하면 재작성도 무조건 생략합니다. `always` 검색에서는 Jev의 검색 생략 판단을 적용하지 않습니다.

| 검색 정책 | 재작성 정책 | Jev 호출 |
| --- | --- | --- |
| `always` | `off` | 없음 |
| `always` | `always` | 없음. 재작성 생성기는 호출 |
| `always` | `conditional` | 1회. 재작성 판단만 사용 |
| `conditional` | `off` | 1회. 검색 판단만 사용 |
| `conditional` | `always` | 1회. 검색이 필요하면 재작성 |
| `conditional` | `conditional` | 1회. 검색·재작성 판단 모두 사용 |

조건부 정책인데 Jev 판단 어댑터가 없거나 재작성을 켰는데 rewriter가 없으면 생성 시 설정 오류를 냅니다.
BM25/reranker도 선택한 어댑터가 없으면 명시적으로 실패하며 Dense로 몰래 대체하지 않습니다.

### 전시실 검색과 전체 KB 검색

Core에 주입하는 환경변수에서 다음 중 하나를 선택한다. 설정은 RAG 인스턴스 생성 시 읽으므로
변경한 뒤 앱을 재시작한다. `.env` 파일을 사용하는 실행에서는 RAG 설정 영역에 추가하면 된다.

```dotenv
# 기존 동작: 현재 작품과 전시관·전시실이 모두 같은 청크
RAG_SEARCH_SCOPE=room
```

```dotenv
# 설정한 RAG_QDRANT_COLLECTION 안의 모든 청크
RAG_SEARCH_SCOPE=corpus
```

`room`은 현재 작품의 전시실을 조회하고 Dense·BM25에 같은 nested 필터를 적용한다.
`corpus`는 전시실 조회와 검색 위치 필터를 생략하고 같은 컬렉션 전체에서 검색한다.
Hybrid의 두 분기도 같은 범위를 사용한다. 전체 KB 모드가 다른 Qdrant 컬렉션까지 검색하거나
모든 청크를 반환한다는 뜻은 아니다. 후보 수·RRF·최종 K는 별도 설정을 그대로 사용한다.

전체 KB 모드에서도 현재 `artwork_id`·연결 `record_ids`와 질문·history를 보존한다.
`linked_to_current_artwork`는 반환 근거가 현재 작품과 연결됐는지를 계속 구분한다.
다른 작품·시대의 정보는 소속을 명시한 비교·배경 설명에 사용하며 현재 작품의 사실로 옮기지 않는다.
UNKNOWN·미등록 작품 처리, 작품별 연결 자료 조회, 사전 자동 해설 조회는 기존 동작을 유지한다.
Core의 입력·출력 계약을 변경하지 않으며 공통 RAG 서비스의 환경 설정으로 선택한다.

생략 시 `room`을 사용하며, 오타·빈 값 등 지원하지 않는 값은 설정 오류로 거절한다.
전시실 조회 실패를 전체 KB 검색으로 자동 전환하지 않는다.
Evaluation에서도 `--search-scope room|corpus`를 선택할 수 있다.
기존 전시실 정답 파일을 corpus에서 사용하면 품질 지표는 N/A다.
범위 비교에는 [전체 KB 정답 파일](evaluation/data/scenario_cases_v2_corpus.json)을 `--cases`로 지정한다.
두 범위에서 같은 정답 집합을 사용하며, 실행 방법과 라벨 검토 내용은 [평가 안내](evaluation/README.md)를 따른다.

### 이전 환경변수에서 전환

`RAG_ROUTING_MODE`, `RAG_REWRITE_DECIDER`는 폐기했습니다. 값이 비어 있어도 환경에 있으면
`RagSettings.from_env()`가 교체 안내와 함께 실패합니다. 새 값과 같이 설정해도 자동으로 무시하지 않습니다.

- 이전 `RAG_ROUTING_MODE=off` → `RAG_RETRIEVAL_POLICY=always`.
- 이전 `RAG_ROUTING_MODE=jev` → `RAG_RETRIEVAL_POLICY=conditional`.
- 이전 `rules` 선택은 제거했습니다. Jev 판단을 쓰려면 `conditional`, 비교 기준 검색은 `always`를 선택합니다.
- `RAG_REWRITE_DECIDER`는 삭제합니다. `RAG_REWRITE_MODE=conditional`의 판단자는 항상 Jev입니다.

Core의 `open_rag()`와 실험실이 사용하는 공통 `build_rag_service()` 모두 다음 설정을 지원합니다.
두 작업을 모두 조건부로 설정해도 Jev는 턴당 한 번만 호출하며, 검색 생략 시 재작성도 생략합니다.

```dotenv
RAG_RETRIEVAL_POLICY=conditional
RAG_REWRITE_MODE=conditional
```

코드 기본값은 `conditional` 검색·`conditional` 재작성입니다. `apps/core/.env.example`이나 개인 `.env`에
명시한 값은 코드 기본값보다 우선하므로, 재작성을 `off`로 지정하면 재작성하지 않습니다.
기존 `.env`에는 위 두 폐기 변수를 삭제·교체해야 합니다. 새 템플릿 변경은 개인 `.env`에 자동 반영되지 않습니다.
나머지 DB·모델·키·검색 방식 설정 이름은 유지합니다. 조건부 정책을 설정하면 공통 조립 함수가
Jev 어댑터를 연결하며, 실제 호출에는 유효한 키와 외부 서비스 연결이 필요합니다.

## 경로별 처리와 한계

- 코드의 문구 규칙으로 의미를 판단하지 않습니다. 인사·요약·명확화 답변도 모두 공통 LLM이 작성합니다.
- Jev의 불필요(`false`) 판단을 낮은 confidence 때문에 실행으로 바꿀 때만 `low_confidence`
  fallback을 기록합니다. 필요한 작업이라는 `true` 판단은 낮은 confidence에서도 그대로 적용합니다.
- Jev 판단이 `TimeoutError`/`OSError`/`RagAdapterError`로 실패하면 검색을 수행하고,
  재작성 모드가 `off`가 아니면 재작성도 시도하며 로그를 남깁니다. 키 누락은 기존처럼 초기화 오류입니다.
  API 어댑터는 공급자 SDK 오류를 `RagAdapterError`로 정규화합니다. 예상하지 못한 구현 오류와
  `CancelledError`는 전파하며, 검색·재작성·생성 단계의 장애를 이 fallback으로 숨기지 않습니다.
  confidence는 정답 확률이 아니며 임계값은 실제 질의로 평가해야 합니다.
- 검색이 필요한데 작품이 없거나 `UNKNOWN`이면 작품 식별 필요 이벤트를 반환합니다.
  `StaticArtworkResolver`에 명시된 작품→KB `record_ids` 매핑이 없어도 검색 불가 상태를 전달합니다.
  Core `artwork_id`와 KB ID가 같다고 가정하지 않습니다.
- 이전 답변의 표현 변경은 검색을 생략할 수 있지만, 기존 답변에 없는 사실을 추가하지 않도록 프롬프트로 제한합니다.
  이는 검증된 근거 캐시가 아닙니다. `TurnContext`에 이전 출처·메시지별 작품 ID가 없으므로
  새 출처를 주장하지 않고, 지칭 대상이나 이전 답변이 없으면 LLM이 확인 질문을 하도록 합니다.
- 재작성 결과는 검색에만 사용합니다. 생성기는 원래 질문과 원래 문맥을 받습니다.
  빈 재작성은 원질의로 돌아가고, 호출 실패나 잘못된 출력은 예외로 전달합니다.
- `room` 검색은 현재 작품이 속한 전시관·전시실을 공통 범위로 사용합니다. 현재 작품의
  `record_ids`로 `doc_type=exhibit` 자료만 조회하여 `metadata.rooms`의 위치 한 쌍을 확정하고,
  Dense·BM25에 동일한 nested 필터를 전달합니다. 같은 방의 다른 작품과 배경 지식도 후보가 됩니다.
  위치 누락·복수 위치·문서 간 불일치는 오류이며, 전체 검색으로 대체하지 않습니다.
  이 모드에서 전시실 밖의 근거는 어댑터 오류입니다. `corpus`는 위치 제한을 적용하지 않으며,
  두 모드 모두 같은 청크 ID의 내용 충돌·잘못된 근거 형식을 오류로 처리합니다.
- 생성 입력에는 검색 범위와 근거의 `record_ids`, `rooms`, `linked_to_current_artwork`를 전달합니다.
  다른 작품의 제작 시기·재질·출토지를 현재 작품의 사실로 적용하지 않도록 구분합니다.
  실험실의 연결 자료 목록은 현재 작품의 `record_ids` 필터를 유지합니다.
- BM25는 문서 적재와 같은 Kiwi 규칙으로 질의를 토큰화하고 `bm25_text`를 검색합니다.
  문서 빈도·길이 통계와 BM25 scoring은 Qdrant가 관리하며 Core 기동 시 문서 색인을 다시 만들지 않습니다.
  한글·한자 혼용 원문을 보존하고, 승인된 벼루의 한국어 표현은 검색용 파생 필드에만 적용합니다.
  반환되는 Evidence의 본문·출처는 Dense와 동일한 원문입니다.
- Hybrid는 Dense와 BM25를 병렬 실행한 뒤 `sum(1 / (RRF_K + zero_based_rank))`로 결합합니다.
  중복 청크는 한 번만 반환하고 동점은 chunk_id 순으로 결정합니다. 원점수 척도를 섞지 않습니다.
- Reranker는 넓은 후보 목록을 받아 순서·점수만 바꿀 수 있습니다. 새 근거나 본문·출처 변경은 거절합니다.
- 빈 근거도 검색 상태와 함께 LLM에 전달해 안내를 생성합니다. 답변 충분성은 현재 프롬프트에서 확인하며,
  별도 의미 기반 evidence 판정기·수치 threshold·문장별 인용 검증은 구현하지 않았습니다.
- timeout은 단계별 await에 적용합니다. 서비스의 retrieval 호출에는 검색 전체 제한도 적용됩니다.
  다음 생성 delta를 기다릴 때만 시간을 재므로 Core의 TTS 소비 대기 시간은 포함하지 않습니다.
  공급자 스트림은 전용 task 한 개에서 관리하고 한 칸 큐로 읽기 선행을 제한합니다.
  Core Voice가 delta마다 다른 task로 읽어도 공급자의 실행 문맥은 유지됩니다.
  취소·조기 종료 시 하위 스트림과 Hybrid 자식 task를 정리합니다.

## 인스턴스 생성·종료와 어댑터 연결

Core는 공개 `open_rag()`를 사용합니다. 설정을 생략하면 답변 서비스용 환경 설정을 읽고,
실험실과 동일한 공통 조립·정책 검증을 사용합니다. 검색 `always`/`conditional`,
재작성 `off`/`always`/`conditional`, Dense/BM25/Hybrid 검색 방식을 조합할 수 있습니다.
기본값은 `conditional` 검색·`conditional` 재작성·전시실 Hybrid이며, `RAG_DECISION_API_KEY`가 필요합니다.
환경변수로 검색·재작성 모두 고정 정책을 선택하면 Jev 키 없이 사용할 수 있습니다.
조건부 검색에서 Jev가 검색을 생략하면 전시실 조회·임베딩·검색·재작성 없이 질문·문맥·이력으로 생성합니다.
`always` 검색·`always` 재작성 조합은 Jev 없이 재작성 모델을 호출합니다.
`stream_answer(..., rerank_enabled=True)`는 해당 질문의 검색 후보를 Cohere로 재정렬합니다.
기본값은 `False`입니다. 실제 재정렬 요청에 `RAG_RERANKER_API_KEY`가 필요합니다.
사전 해설을 찾았거나, 검색을 생략했거나, 후보가 비어 있으면 Cohere 호출을 건너뜁니다.
`RAG_RERANKER_MODEL`이 비어 있으면 실험실과 같은 `rerank-v5.0-fast`를 사용합니다.

```python
from glance_core.rag import open_rag

async with open_rag(artwork_to_record_ids) as rag:
    async for event in rag.stream_answer(context, question, rerank_enabled=True):
        ...  # 이 턴의 이벤트를 처리합니다.
```

시작 시 선택 모드의 필수 키와 매핑을 검증하고 기존 collection의 Dense 또는 BM25 계약을
조회합니다. BM25 단독 검색에는 임베딩 키가 필요하지 않습니다. `RAG_GENERATION_PREWARM=true`이면
같은 모드와 생성 등급으로 고정 few-shot 프롬프트를 한 번 예열합니다. 초기화 실패·본문 예외·취소 시에도
소유한 HTTP 클라이언트를 닫습니다. 진행 중인 턴과 반환 스트림은 Core가 블록 종료 전에 정리합니다.
설정을 직접 준비하면 `open_rag(mapping, settings=settings)`로 전달할 수 있습니다.
같은 설정·작품 문맥·질문을 주면 실험실과 같은 RAG workflow를 실행합니다. 실험실의
자동 해설 문구·프리셋 선택·상세 기록 화면은 호출자 기능이며 Core의 세션·자동 해설 정책을 덮어쓰지 않습니다.
Core lifespan 적용과 환경변수는 [인수 문서](../../../../../docs/rag-core-handoff.md)를 참고합니다.

실험실은 `runtime.py`의 `build_rag_service()`에 설정·열린 클라이언트·작품 매핑·선택적 관찰자를
전달합니다. 이 공통 조립 함수는 조건부 판단·재작성을 지원하지만 외부 호출이나 클라이언트 종료는
하지 않습니다. collection 검사와 클라이언트 수명은 호출한 쪽이 관리합니다.

어댑터를 직접 교체하는 경우 `interfaces.py`의 계약에 맞춰 아래처럼 조립할 수도 있습니다.
변수들은 주입할 어댑터 인스턴스입니다. 실제 Dense·임베딩·Jev·생성의 공통 조립은
`runtime.py`의 `build_rag_service()`에 있습니다.

```python
from glance_core.rag import RagService, RagSettings
from glance_core.rag.llm import PromptAnswerGenerator, PromptQueryRewriter
from glance_core.rag.retriever import ConfigurableRetriever, StaticArtworkResolver

settings = RagSettings.from_env()
retriever = ConfigurableRetriever(
    settings,
    embedder=query_embedder,
    dense_store=qdrant_dense_store,
    bm25_store=bm25_store,       # 선택한 모드에서만 필요
    reranker=reranker,           # 활성화한 경우만 필요
)
service = RagService(
    settings,
    resolver=StaticArtworkResolver(artwork_to_record_ids),
    retriever=retriever,
    generator=PromptAnswerGenerator(answer_text_model),
    decision_model=jev_decision_model,
    rewriter=PromptQueryRewriter(rewrite_text_model),
)
```

실제 클라이언트 생성·종료는 조립한 쪽이 소유합니다. 한 턴 종료로 공유 클라이언트를 닫지 않습니다.
기존 `glance_text_v1`은 Dense 전용으로 사용할 수 있습니다. BM25·Hybrid에는
`--with-bm25`로 구축한 컬렉션(예: `glance_text_hybrid_v1`)과 `metadata.glance_bm25` 계약이 필요합니다.
같은 컬렉션에서 세 검색 방식을 비교할 수 있으며, 원래 Dense 벡터를 재임베딩하지 않습니다.
공급자 의존성은 Core의 선언과 lock을 함께 갱신합니다. 현재 실제 HTTP 어댑터는 `httpx`,
실험 응답의 취소 정리는 `anyio`를 직접 의존성으로 사용합니다.

## 검증

저장소 루트에서 외부 DB/API 없이 실행합니다.

```bash
uv run --project apps/core --locked python -m unittest discover -s apps/core/src/glance_core/rag/tests -v
```

RAG 테스트는 정책 2×3 조합의 Jev 호출 수·두 판단값 적용·판단 실패 복구·폐기 설정 거절과,
검색 모드별 호출·RRF·동일 전시실 필터·재정렬·입력 snapshot·Core 이벤트 타입 및
미확정 사실 질문의 생성 생략, 인사·이력 요약·근거 부족 안내의 생성 경로를 검사합니다.
Core의 고정 안내 콜백이 호출되지 않는 것과 오류·취소·소비자 조기 종료도 검사합니다.
기존 CI의 `apps/core/tests` 검색에는 이 디렉터리가
포함되지 않으므로 RAG 테스트의 CI 연결은 후속 작업입니다.
기본 대역 검사는 실제 검색·한국어 답변 품질이나 카메라부터 음성까지의 E2E를 대신하지 않습니다.
실제 공급자 연결과 실험실 시나리오는 [테스트 안내](tests/README.md)의 명시적 옵션으로 실행합니다.
