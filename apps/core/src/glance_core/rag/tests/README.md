# RAG 테스트

## 기본 단위 테스트

저장소 루트에서 실행한다. 별도의 실제 API 호출 플래그가 없으면 외부 연결 테스트는 skip된다.

```bash
uv run --project apps/core --locked python -m unittest discover -s apps/core/src/glance_core/rag/tests -v
```

`test_retriever.py`, `test_service.py`는 기존 대역 기반 실행 흐름 검증이다.
`test_live_support.py`는 아래 smoke 도구의 설정·JSON/SSE 파서를 네트워크 없이 검사한다.
`test_runtime.py`는 공개 생성 함수와 실제 어댑터를 HTTP 대역으로 연결해, Core 이벤트·오류·취소와
클라이언트 수명을 확인한다. 운영 조립 함수는 테스트 전용 `live_support.py`를 사용하지 않는다.

## Qdrant 1.20 BM25 실제 검사

`test_lexical.py`는 실제 Kiwi 토큰화와 승인된 검색용 한국어 표현을 확인합니다.
`test_bm25_live.py`는 별도 옵션을 켰을 때 임시 컬렉션을 생성해 native BM25의
필터·무일치·원문 보존·Hybrid 결합을 확인하고 자신이 만든 컬렉션만 삭제합니다.
임베딩·LLM API는 호출하지 않으며 Hybrid의 Dense 질의 벡터는 테스트용 고정값입니다.

```bash
RAG_RUN_BM25_LIVE_TESTS=1 RAG_BM25_TEST_URL=http://localhost:6333 \
  uv run --project apps/core --locked python -m unittest discover \
  -s apps/core/src/glance_core/rag/tests -p test_bm25_live.py -v
```

검색 품질 비교용 질의와 관련 문서는 `data/retrieval_cases.json`에 있습니다.
같은 컬렉션·작품 범위·질의·final K에서 Dense/BM25/Hybrid를 비교합니다.
관련 문서는 `parent_doc_id` 기준이며, 같은 부모의 여러 청크를 별도 정답으로 중복 집계하지 않습니다.
초기 비교는 재작성·reranker를 끄고, 근거 부족 질문은 검색 결과의 유무가 아닌 생성 답변의
사실 범위를 별도로 평가합니다. 소수의 회귀 사례는 일반적인 검색 품질 보장을 뜻하지 않습니다.

## 2026-11-04 · Native BM25·Hybrid 검증

기존 `data/qdrant/`를 별도 경로에 복사해 Qdrant 1.20.0에서 열었으며, 원본 저장 파일은 변경하지 않았다.
현재 청크 파일과 기존 컬렉션의 370개 chunk ID가 일치했다. `glance_text_hybrid_v1`에 기존 벡터를
재사용해 370개를 적재·대조했고, 승인된 벼루 표현은 1개 청크에만 적용됐다. 재시작 후에도
`ready` 표식과 한국어 BM25 검색, 원문 본문 보존을 확인했다.

RAG 검사 172개 중 164개가 통과하고 명시적 외부 연결 검사 8개는 건너뛰었다. 별도로 실제 Qdrant의
BM25·필터·Hybrid 검사 3개, 적재 검사 21개, Core 회귀 153개, Web RAG 실험실 검사 40개가 통과했다.
TypeScript 검사와 Vite 빌드도 통과했다. Chromium에서 세 모드의 실제 검색·LLM 응답·시간 표시·
후보 비교·JSONL 다운로드와 390px 화면의 가로 넘침 여부를 확인했다.

14개 고정 질의를 재작성·재정렬 없이 같은 컬렉션에서 한 번씩 실행한 검색 결과다. 부모 문서 기준으로
집계했으며 Kiwi 예열 후의 시간이다. Dense·Hybrid는 각각 실제 질의 임베딩 API를 호출했다.

| 검색 방식 | 기대 근거가 top-5에 포함된 질의 | MRR@5 | 검색 시간 p50 |
| --- | ---: | ---: | ---: |
| Dense | 14/14 | 0.798 | 163.15ms |
| BM25 | 12/14 | 0.714 | 5.43ms |
| Hybrid | 14/14 | 0.833 | 158.42ms |

BM25는 “금빛은 어떻게 낸 건가요?”, “무학대사와는 어떤 관계인가요?”에서 빈 결과를 반환했다.
이 결과는 의미·표기 차이에 대한 한계를 보여 주며, 일반적인 정확도나 운영 p95의 보장은 아니다.
브라우저의 BM25 답변 1건에는 한국어 문장에 외국어 단어가 섞였으므로, 연결 성공을 생성 품질 합격으로
해석하지 않는다. 상세 산출물은 Git에서 제외되는 `data/artifacts/knowledge-index/`의
`hybrid-indexing-report.json`, `retrieval-evaluation-report.json`, `hybrid-restart-report.json`이다.
검증 컬렉션의 `glance_text_hybrid_v1.snapshot`도 같은 디렉터리에 저장했다. 이 snapshot은 1.20에서 생성했다.

## Core용 runtime 실제 연결 테스트

`test_runtime_live.py`는 공개 `open_rag()`로 생성한 서비스에 뿔잔(`760_27001`)의 실제
작품 문맥과 질문을 전달한다. `SourcesFound`가 먼저 오고 비어 있지 않은 `TextDelta` 답변이
정상 완료되는지 확인한다. 키·설정·DB 연결 오류는 skip이나 가짜 답변으로 대체하지 않는다.

기존 Qdrant collection이 실행 중인 호스트에서 다음과 같이 실행한다.

```bash
RAG_RUN_RUNTIME_LIVE_TESTS=1 RAG_QDRANT_URL=http://localhost:6333 \
  RAG_RETRIEVAL_POLICY=always RAG_REWRITE_MODE=off \
  RAG_RETRIEVAL_MODE=dense RAG_RERANK_ENABLED=false \
  uv run --project apps/core --locked --env-file apps/core/.env \
  python -m unittest discover -s apps/core/src/glance_core/rag/tests -p test_runtime_live.py -v
```

정책 환경변수는 이 명령의 프로세스에만 적용하고 개인 `.env`를 변경하지 않는다.
`RAG_EMBEDDING_API_KEY`, `RAG_LLM_API_KEY`를 사용하며 Jev 키는 필요하지 않다.
collection 조회·검색과 임베딩 1회·답변 생성 1회를 요청한다. 색인 생성·적재·삭제는 하지 않는다.
정상 완료는 실제 어댑터의 Responses API 완료 이벤트 검사까지 포함하지만, 답변 품질이나 음성 E2E의 합격 판정은 아니다.

## 실제 연결 smoke 테스트

`test_live_connections.py`는 **뿔잔(`760_27001`)**과 **“뿔잔을 가야에서 만들었다고 보는 이유는 무엇인가요?”**로 연결을 검사한다.
정답률·검색 순위·Jev 판단의 옳고 그름·답변 만족도·속도는 통과 조건으로 삼지 않는다.

1. 실제 OpenAI 질의 임베딩으로 Qdrant `glance_text_v1`을 검색하고, 해당 record_id의 청크 본문과 메타데이터가 반환되는지 확인한다.
2. 실제 Jev에 두 질문을 한 요청으로 보내 검색/재작성 판단이 올바른 형식으로 반환되는지 확인한다. `RagService`의 fallback을 거치지 않으므로 API 실패가 성공으로 숨겨지지 않는다.
3. 실제 검색기와 OpenAI 생성기를 `RagService`에 주입해 `SourcesFound`와 `TextDelta`, 비어 있지 않은 답변, Responses API의 정상 완료까지 확인한다.

각 테스트는 독립적으로 실행한다. 전체 한 번 실행 시 임베딩 2회, Jev 1회, 답변 생성 1회를 요청하며 자동 재시도는 하지 않는다.
기존 collection은 조회만 하고 만들거나 삭제·적재하지 않는다. 테스트용 artwork_id와 KB record_id가 같다는 매핑을 명시적으로 등록한다.

### 환경과 실행

`apps/core/.env`의 `RAG_EMBEDDING_API_KEY`, `RAG_LLM_API_KEY`, `RAG_DECISION_API_KEY`와 모델·collection 설정을 사용한다.
`RAG_QDRANT_API_KEY`는 인증을 사용하지 않는 로컬 Qdrant에서 비워 둔다. 키를 파일 밖으로 출력하거나 테스트 결과에 저장하지 않는다.
실행을 명시했는데 키·설정·DB·API 연결이 없으면 skip하지 않고 실패한다.

호스트에서 실행할 때의 명령:

```bash
RAG_RUN_LIVE_TESTS=1 RAG_SMOKE_QDRANT_URL=http://localhost:6333 \
  uv run --project apps/core --locked --env-file apps/core/.env \
  python -m unittest discover -s apps/core/src/glance_core/rag/tests -p test_live_connections.py -v
```

Core 컨테이너에서는 같은 네트워크의 `http://qdrant:6333`을 사용한다. 테스트 파일 자체는 `.env`를 자동 로드하지 않으며 실행 명령이 주입한다.
임베딩 키가 비어 있고 이번 테스트에서만 LLM용 OpenAI 키를 함께 사용하려면 위 명령에 `RAG_SMOKE_REUSE_LLM_KEY=1`을 추가한다.
이 옵션은 개인 `.env`를 변경하지 않으며, 해당 OpenAI 키에 임베딩 호출 권한도 있어야 한다.

연결 확인을 위해 테스트 프로세스에서 검색 정책 `always`, 재작성 `off`, 검색 방식 `dense`, 재정렬 비활성을 사용한다.
Jev는 독립 테스트에서 직접 호출한다. 조건부 라우팅·질의 재작성까지의 실제 시나리오 연동은 이번 검증 범위에 포함하지 않는다.
생성 요청은 설정된 모델에 `reasoning.effort=none`, `max_output_tokens=1024`, `store=false`, `stream=true`를 사용한다.
현재 선택한 `gpt-6-luna`를 기준으로 한 호출 옵션이며, 생성 모델을 바꾸면 지원 옵션을 확인해야 한다.

### 운영 코드와의 경계

`live_support.py`는 실제 HTTP 요청을 보내는 **테스트 전용 어댑터**다. 표준 라이브러리로 REST/SSE를 읽어 Core 환경에 새 의존성을 추가하지 않는다.
동기 네트워크 작업은 스레드에서 실행하며 socket timeout으로 제한한다. 운영 수준의 즉시 네트워크 취소·connection pooling·재시도는 제공하지 않는다.
`main.py`의 `FakeRag`나 운영 어댑터를 교체하지 않는다. 통과는 이 테스트에서 실제 공급자 연결과 RAG 이벤트 반환을 확인했다는 뜻이다.

사용한 API 규격: [OpenAI streaming](https://developers.openai.com/api/docs/guides/streaming-responses),
[Jev native API](https://docs.typesafe.ai/introduction/quickstart),
[Qdrant v1.19 Query API](https://api.qdrant.tech/v-1-19-x/api-reference/search/query-points).

## 2026-11-03 실행 확인

Docker Compose로 실행한 Qdrant의 `glance_text_v1`과 `apps/core/.env` 설정으로 확인했다.
RAG 테스트는 실제 연결 3개를 포함한 63개, Core 테스트는 109개가 모두 통과했다.
두 실행 모두 실패·오류·skip은 없었다.

```bash
RAG_RUN_LIVE_TESTS=1 RAG_SMOKE_QDRANT_URL=http://localhost:6333 \
  uv run --project apps/core --locked --env-file apps/core/.env \
  python -m unittest discover -s apps/core/src/glance_core/rag/tests -v

uv run --project apps/core --locked python -m unittest discover -s apps/core/tests -v
```

| 확인 항목 | 실제 실행 결과 |
| --- | --- |
| RAG 단위·파서 테스트 | 60개 통과. 설정·검색·프롬프트·이벤트·취소 및 smoke 도구의 파서를 확인 |
| OpenAI 질의 임베딩 → Qdrant 검색 | 통과. `760_27001`에 연결된 본문 포함 근거 3개 반환 |
| Jev `jev-1.14.0` | 통과. 한 요청에서 두 Choice 판단의 형식 확인 |
| OpenAI `gpt-6-luna` → 답변 스트림 | 통과. `SourcesFound`·`TextDelta`, 비어 있지 않은 답변과 `response.completed` 정상 완료 확인 |
| Core 테스트 | 109개 통과. 문맥·이력·RAG 이벤트 소비·음성 처리·WebSocket·취소 동작 확인 |

이번 실행에서 실제 생성된 답변은 다음과 같다.

> 굽다리의 형태가 곡선적이어서 가야 지역에서 만든 것으로 추정합니다. 다만 정확한 출토지는 알 수 없어, 제작지가 확정된 것은 아닙니다.

이전 실행의 HTTP 403 `model_not_found`는 이번에는 재현되지 않았다. 모델 대체 없이 설정된
`gpt-6-luna`로 완료했으며, 임베딩과 생성에는 각각 설정된 `RAG_EMBEDDING_API_KEY`,
`RAG_LLM_API_KEY`를 사용했다. LLM 키를 임베딩 키의 대체값으로 사용하지 않았다.
Core 테스트에서는 Starlette의 `httpx` 사용에 대한 `StarletteDeprecationWarning`이 출력됐지만
테스트 실패는 없었다.

이 결과는 대역 기반 동작 검증과 실제 공급자 연결 확인이다. 조건부 Routing·Rewriting을
포함한 실제 대화 시나리오, 검색·답변 품질, Web·Voice까지 연결한 전체 E2E는 검증하지 않았다.

## RAG 실험실 구현 후 검증 — 2026-11-03

`test_adapters.py`, `test_trace.py`, `test_lab.py`는 새 실제 어댑터의 요청·응답과
실행 관찰, 랩 API·history·만료·상한·취소를 외부 API 없이 검사한다.
RAG 디렉토리 전체 100개 중 96개가 통과하고, 명시적 실행이 필요한 실제 연결 4개는 skip됐다.
기존 `apps/core/tests` 전체는 이번 구현 검증에서 실행하지 않았다.

```bash
uv run --project apps/core --locked python -m unittest discover -s apps/core/src/glance_core/rag/tests -v
node apps/web/tests/rag-lab.test.mjs
npm --prefix apps/web run build
```

Web 실험실 테스트 16개와 타입 검사·정적 빌드가 통과했다. 기본·개발 Compose의
`--profile rag` 설정 검사도 통과했다. 브라우저에서는 실제 Core에 연결해 자동 해설·후속 질문·요약,
입력 history·프롬프트 확인, JSONL 다운로드, 중단·작품 변경 및 390px 모바일 화면을 확인했다.
브라우저 검증용 Core는 `VISION_FAKE=1`을 사용했으며, RAG는 실제 Qdrant·공급자 API를 호출했다.

`test_lab_live.py`는 랩 API를 통해 실제 어댑터를 사용하는 별도 선택 테스트다.
기본은 뿔잔의 세 단계이며 `RAG_LAB_ALL_SCENARIOS=1`이면 현재 13개 작품의 39턴을 실행한다.
아래 2026-11-03 실행 당시에는 11개 작품의 33턴 모두 정상 완료했고, 작품별 자료 조회·검색 범위·실제 이전 답변을 포함한
history·생성 프롬프트·종료 이벤트를 확인했다. Qdrant는 조회만 했다.

```bash
RAG_QDRANT_URL=http://localhost:6333 RAG_RUN_LAB_LIVE_TESTS=1 RAG_LAB_ALL_SCENARIOS=1 \
  uv run --project apps/core --locked --env-file apps/core/.env \
  python -m unittest discover -s apps/core/src/glance_core/rag/tests -p test_lab_live.py -v
```

실행 중 일부 Jev 판단은 confidence 기준에 따라 원질의 검색으로 돌아갔다.
이는 실제 적용 경로로 표시하며 재작성 성공으로 세지 않는다. 이 테스트는 기대 답변과의
의미 일치나 답변 품질을 자동 채점하지 않으며, 실제 음성·카메라 E2E도 포함하지 않는다.

## 공통 runtime 도입 후 검증 — 2026-11-03

RAG 디렉토리 전체 118개 중 113개가 통과하고, 별도 실행이 필요한 실제 연결 5개는 skip됐다.
새 runtime 테스트는 기준선 설정 거절, 필수 키·매핑 검증, 초기화 실패·timeout·취소 및
본문 예외에서 클라이언트 종료, Core 이벤트와 오류 전파, 한 턴 취소 후 클라이언트 재사용을 확인했다.
실험실은 공통 조립 경로에서도 기준선·조건부 프리셋, 관찰 이벤트와 history를 유지한다.

```bash
uv run --no-sync --project apps/core --locked \
  python -m unittest discover -s apps/core/src/glance_core/rag/tests -v
```

별도로 `test_runtime_live.py` 1개가 통과했다. 기존 `data/qdrant/`의 복사본을 임시 Qdrant
컨테이너에 연결하고 `RAG_QDRANT_URL=http://localhost:16333`으로 실행했다. 공개 `open_rag()`가
실제 뿔잔 문맥·질문에서 `SourcesFound`와 비어 있지 않은 `TextDelta`를 반환하고 정상 완료했다.
기준선은 `always/off/dense/재정렬 끔`이며 Jev를 호출하지 않았다.

```bash
RAG_RUN_RUNTIME_LIVE_TESTS=1 RAG_QDRANT_URL=http://localhost:16333 \
  RAG_RETRIEVAL_POLICY=always RAG_REWRITE_MODE=off \
  RAG_RETRIEVAL_MODE=dense RAG_RERANK_ENABLED=false \
  uv run --no-sync --project apps/core --locked --env-file apps/core/.env \
  python -m unittest discover -s apps/core/src/glance_core/rag/tests -p test_runtime_live.py -v
```

이번 검증은 이미 설치된 Core 환경을 사용해 `--no-sync`로 실행했다. 테스트용 컨테이너는
종료·자동 삭제했으며 원본 collection은 수정하지 않았다. 이번 변경에서 Core 전체 테스트나
음성·카메라 E2E, 11개 작품의 실제 랩 시나리오 전체를 다시 실행하지는 않았다.
