# RAG 실험실

시나리오의 13개 작품에 대해 연결 자료·검색·프롬프트·답변을 확인합니다.
흑색 도기 크라테르(`760_50000`)와 청자 새모양 주자(`760_50001`)를 포함합니다.
화면은 기존 Web의 `/rag_lab`, API는 기존 Core의 `/api/rag-lab`을 사용합니다.
별도 실험 서버나 포트는 추가하지 않습니다.

## 실행

저장소 루트에서 Web·Core·Vision과 Qdrant를 실행합니다.
Qdrant는 기본 서비스에 포함되어 있으므로 별도 프로필을 지정하지 않습니다.

```bash
docker compose build --provenance=false
docker compose up -d --wait
```

접속 주소는 `http://localhost:8080/rag_lab`입니다. 개발용 실행은 다음과 같습니다.

```bash
docker compose -f compose.yaml -f compose.dev.yaml up --build --watch
```

일반 실행은 다음 명령으로 Web·Core·Vision·Qdrant를 함께 종료합니다.

```bash
docker compose down
```

개발용 실행은 `Ctrl+C`를 누른 뒤 `docker compose -f compose.yaml -f compose.dev.yaml down`으로
정리합니다. bind mount로 연결한 `data/qdrant/`의 데이터는 유지되며 `-v`는 필요하지 않습니다.

서버의 `apps/core/.env`에 답변 생성용 `RAG_LLM_API_KEY`를 설정합니다.
Dense·Hybrid에는 `RAG_EMBEDDING_API_KEY`, 조건부 실행에는 `RAG_DECISION_API_KEY`도 필요합니다.
BM25 기준 실행은 임베딩·Jev 키 없이 사용할 수 있습니다. Core 컨테이너에서는
`RAG_QDRANT_URL=http://qdrant:6333`, 호스트에서 Core를 직접 실행하면
`http://localhost:6333`을 사용합니다. 키는 브라우저나 실행 기록으로 보내지 않습니다.

기존 `glance_text_v1` collection이 필요합니다. 시작할 때 모델을 호출하거나 색인을
만들지 않습니다. BM25·Hybrid에는 Qdrant 1.20 이상과 Kiwi 규칙에 맞춘 native BM25 text 색인이 필요합니다.
색인 준비는 [knowledge-index](../../../../../../pipelines/knowledge-index/README.md)를 따릅니다.
상태 조회는 Dense의 모델·차원·거리 계약과 BM25의 text 색인·토큰화 계약을 따로 확인하며,
실제 공급자 권한·답변 생성 성공은 실행 결과에서 확인합니다. 설정이 잘못되어도
기존 Core 서버는 기동하고 실험실에서 준비 오류를 표시합니다.
`/status`의 `modes`에는 `dense`, `bm25`, `hybrid`별 `ready`와 `error`를 담습니다.
기존 최상위 `ready`는 서버 기본 검색 모드의 상태이며, 화면은 선택한 모드의 준비 상태를 사용합니다.
BM25는 `glance_bm25_corpus.status=ready`인 적재 완료 컬렉션만 사용합니다. 배치 적재·검증이
중단되어 `building`으로 남으면 BM25·Hybrid는 준비 오류를 표시합니다. 이 표식은 Qdrant의
`green/yellow/grey` 최적화 상태와 별개이며, `grey` 허용 정책은 유지합니다.
Dense 임베딩 키·색인이 없어도 BM25를, BM25 색인이 없어도 Dense를 사용할 수 있습니다.
Hybrid는 두 검색 모두 준비되어야 하며, 실패한 검색을 조용히 다른 검색으로 대체하지 않습니다.

컬렉션 상태는 `green`, `yellow`, 최적화 대기 상태인 `grey`까지 허용합니다. `grey`에서는
미색인 데이터를 전체 스캔할 수 있어 검색 지연이 증가할 수 있습니다. 모델·차원·거리 검증은
계속 적용하며, `red`나 알 수 없는 상태는 거부합니다. 상태 조회가 최적화를 자동 재개하지는 않습니다.

## 사용 흐름

1. 작품을 선택하면 `metadata.record_ids`로 연결된 문서와 청크를 조회합니다.
   이는 전체 연결 자료이며, 질문으로 검색한 근거와 구분합니다. 이 조회에는 임베딩 API 키가 필요하지 않습니다.
   `bm25_source_text`, `bm25_text`, `bm25`가 있으면 검색 원문·토큰화 결과·색인 메타데이터도 확인할 수 있습니다.
2. **자동 해설 생성**은 “{선택한 작품명}에 대해 짧게 소개해 주세요.”로 실행합니다.
   `is_auto_commentary=True`를 전달해 저장된 작품별 소개문을 먼저 사용합니다. 적중하면 Jev·재작성·
   임베딩·검색·LLM 생성 없이 출처와 본문을 반환하고, 실제 반환한 해설을 assistant 이력에 남깁니다.
   미적중이면 항상 검색·재작성 끔과 화면에서 선택한 검색 방식으로 돌아갑니다. 이때 BM25도 작품명
   토큰으로 근거를 찾을 수 있도록 제목을 포함한 질문을 유지합니다. 새 대화의 첫 해설뿐 아니라
   자동 해설 버튼으로 시작하는 `kind=intro` 요청에 적용됩니다. 일반 질문에는 플래그를 켜지 않습니다.
   기존 키·검색 모드 준비 조건과 실행 전 Qdrant collection 확인은 유지되므로 DB 없이 실행하는 기능은 아닙니다.
3. **질의응답**은 조건부 검색·재작성을 기본으로 사용합니다. 비교할 때는
   항상 검색·재작성 끔의 기준 방식을 선택합니다. 이 정책과 별도로 Dense·BM25·Hybrid를 고릅니다.
   Dense는 의미 검색, BM25는 Kiwi 토큰을 이용한 Qdrant native 검색이며, Hybrid는 두 결과를 RRF로 결합합니다.
   **검색 범위**에서 `현재 전시관·전시실` 또는 `전체 KB`를 선택합니다. 전자는 같은 방의 다른 작품과
   배경 지식까지, 후자는 설정한 컬렉션의 모든 청크를 검색 대상으로 사용합니다.
   처음에는 서버의 `RAG_SEARCH_SCOPE` 값으로 선택하며, 환경변수가 없으면 `room`입니다.
   사용자가 바꾼 선택은 연결 상태를 새로고침해도 유지되고, 실행·중단 처리 중에는 범위 선택을 잠급니다.
   전시실 모드에서 위치가 없거나 문서 간에 다르면 오류를 표시하며 전체 KB로 자동 전환하지 않습니다.
   연결 자료 목록은 검색 범위와 관계없이 현재 작품에 연결된 자료만 보여줍니다.
   적용한 범위는 `run_started.settings.search_scope`와 Retrieval의 `scope.search_scope`, 전시실은 `scope.room`,
   근거의 위치는 `rooms`, 현재 작품 연결 여부는 생성 프롬프트의 `linked_to_current_artwork`에서 확인합니다.
   **최종 근거 수**에 답변 생성기에 전달할 최대 청크 수를 입력합니다. 비워 두면 서버 기본값(통상 5개)을
   선택한 검색 방식의 후보 한도 안에서 적용합니다. 입력란에는 현재 기본값과 허용 범위가 표시됩니다.
   설정한 최대 개수는 실행 기록에서, 실제 전달한 개수는 **검색 근거** 탭에서 확인할 수 있습니다.
   **검색 후보 재정렬**은 기본값이 끔입니다. 서버에 `RAG_RERANKER_API_KEY`를 설정하고
   `Cohere 사용`을 선택하면 검색 후보를 `RAG_RERANK_CANDIDATES`개까지 재정렬한 뒤 최종 근거를 고릅니다.
   기본 모델은 `rerank-v5.0-fast`이며 `RAG_RERANKER_MODEL`로 바꿀 수 있습니다.
   사전 해설 적중, 검색 생략, 빈 결과에서는 Cohere 호출을 건너뜁니다.
   실행 화면의 **Retrieval · 전체 → Cohere 재정렬**에 요청과 응답 검증에 걸린 시간이 ms로 표시됩니다.
   **답변 생성 프롬프트**에서 기본 지침(Zero-shot) 또는 같은 지침에 답변 예시를 더한 Few-shot을 선택합니다.
   같은 작품과 질문으로 비교할 때는 각 실행 전에 새 대화를 시작하고 검색 설정을 동일하게 맞춥니다.
   Augmented Prompt의 답변 생성 요청에서 두 실행의 근거와 순서, 대화 이력이 일치하는지 확인할 수 있습니다.
   사전 해설 적중 시에는 답변 생성 프롬프트가 사용되지 않습니다.
4. 대화의 턴을 선택해 실제 Routing 판단·fallback·검색 질의·후보·최종 근거를 봅니다.
   Routing의 `raw_decision`에는 `retrieval_confidence`와 `rewrite_confidence`가 각각 남습니다.
   최종 `needs_retrieval`/`needs_rewrite`와 `retrieval_reason`/`rewrite_reason`을 함께 확인합니다.
   조건부 작업은 `false`이면서 자체 confidence가 기준값 이상일 때만 생략합니다.
   `confident_skip`은 확신 있는 생략, `low_confidence`는 불확실한 생략 판단을 실행으로 보완한 경우입니다.
   `retrieval_not_requested`는 검색 생략 때문에 재작성도 생략한 경우이며, 고정 설정은 `policy_always`/`policy_off`입니다.
   Augmented Prompt에는 모델에 전달한 `instructions`와 `input_text`를 그대로 표시합니다.
   검색을 생략한 경우에도 상태와 이유를 표시합니다.
5. 필요한 기록을 선택하거나 전체 보관 기록을 JSONL로 다운로드합니다.

사전 해설 적중 턴에는 **사전 해설** 표시와 `auto_commentary.status=hit`, 문안 버전·KB 버전이 남습니다.
이 경우 선택한 범위로 검색하지 않았으므로 화면에 `검색 미실행`으로 표시합니다.
실행 과정의 판단·재작성·검색·생성 시간은 숫자 0이 아닌 **생략**으로 표시합니다. 전체 경과와 첫 답변
시간에는 실행 전 collection 확인 등이 포함됩니다. 검색 근거 탭은 사전 문안 작성 당시 출처를 보여 주며,
검색 점수·순위나 이번 요청의 생성 프롬프트를 만들지 않습니다. 미적중(`miss`) 턴은 사유와 기존 실시간
RAG 실행 결과를 함께 표시합니다. JSONL 다운로드에는 두 경우의 원래 이벤트를 모두 보존합니다.
자동 해설을 실시간 RAG로 비교하려면 같은 작품에서 제목을 포함한 소개 요청을 일반 질문으로 보내고
기준 프리셋을 선택합니다. 이 실행은 사용자 질문으로 history에 들어가므로 자동 해설 턴과 구분합니다.

Jev confidence와 검색 점수는 정답 확률이 아닙니다. 검색된 근거가 있어도 질문의 세부사항을
뒷받침하지 못할 수 있습니다. 시나리오 질문과 기대 답변은 [평가 문서](../../../../../../docs/rag-scenario-test.md)를
참고하되, 패키지의 `scenarios.py`에는 작품·질문만 넣고 기대 답변은 생성 입력에 넣지 않습니다.
검색 근거 표는 Dense 코사인 원점수·BM25 원점수·각 분기의 순위·RRF 결합 점수를 구분합니다.
원점수는 서로 직접 비교하거나 더할 수 없습니다. 화면의 순위는 1부터 표시하며 RRF 계산의
순위 기준과 `rrf_k`는 `retrieval_fusion` 기록에 남습니다. 검색 방식·범위 변경은 이력을 초기화하지 않으므로,
같은 조건으로 비교하려면 각 조합에서 새 대화를 시작합니다.
범위 선택은 해당 실험의 설정 사본에만 적용되며 서버 환경변수나 일반 Core 세션의 설정을 변경하지 않습니다.
범위를 바꾸어 실험할 때 앱을 재시작할 필요는 없습니다.

## 세션과 기록

### 단계별 시간

선택한 실행의 Routing·Rewriting·Retrieval·Generation 경과 시간을 실행 중에도 표시합니다. 진행 중에는
서버 이벤트의 실행 경과 시간을 기준으로 브라우저의 단조 시계로 추정하고, 단계 종료 후에는
서버에서 측정한 소요 시간으로 고정합니다. 이 표시는 백분율 진행률이나 예상 완료 시간이 아닙니다.

- Routing: Jev 판단 호출부터 응답 타입 검증까지. 검색·재작성 필요 여부를 한 번의 호출로 판단하며
  고정 정책으로 모델을 호출하지 않으면 생략으로 표시합니다. 확신이 낮은 false를 실행으로 바꾸면
  측정된 시간을 유지하고 기본 정책 적용을 표시합니다. 판단 오류 시에는 검색하고 off가 아닌 재작성을
  시도하며, 오류 후 기본 정책으로 표시합니다. 취소는 복구하지 않습니다.
- Rewriting: 재작성 호출부터 문자열 검증·검색 질의 확정까지. 재작성 프롬프트 준비·텍스트 스트림
  수신과 정리를 포함합니다. 정책·검색 생략·작품 미확정 등으로 호출하지 않으면 생략으로 표시합니다.
  빈 재작성 결과로 원질문을 유지하더라도 실제 호출 시간은 완료로 남깁니다.
- Retrieval: 재작성 완료 후 전시실 조회부터 결과 검증까지. 위치 확인·질의 임베딩·벡터 검색·근거 선택을
  포함하며 Routing·Rewriting과 사전 collection 확인은 제외합니다.
  전시실 조회 시간은 Retrieval 전체에 포함되며 별도 하위 시간으로 표시하지 않습니다.
- Retrieval 아래에는 `Embedding 전체`, `Qdrant Dense`, `Kiwi 토큰화`, `Qdrant BM25`, `RRF 결합`을
  밀리초(ms) 단위로 표시합니다. Dense의 두 구간은 질의 임베딩·반환 벡터 검증과 Dense 검색·반환 근거 검증입니다.
  `OpenAI 처리 시간`은 Embedding 응답 헤더의 `openai-processing-ms`를 별도로 표시합니다.
  전체 Embedding 시간에 포함되는 서버 보고값이며 순수 모델 추론 시간으로 단정하지 않습니다.
  헤더 누락·빈 값·음수·비수치·무한대는 미측정, 0은 유효한 측정값입니다. 전체 시간과의 차이에는
  네트워크·연결 대기·클라이언트 처리 등이 포함되므로 네트워크 지연으로 표시하지 않습니다.
  값은 `embedding_response.openai_processing_ms`와 종료 이벤트의
  `timings.embedding.openai_processing_ms`에 보존됩니다. 헤더가 없는 응답은 null이며,
  응답 전 연결 실패나 과거 기록에는 필드가 없을 수 있습니다. 본문 수신 중 취소되어도 받은 값은 유지합니다.
  BM25의 두 구간은 질의 토큰화와 native text 검색이며, Hybrid만 RRF 결합을 실행합니다.
  BM25에서는 임베딩·Dense 검색을, Dense에서는 BM25·RRF를 생략으로 표시합니다.
  토큰화 결과가 비면 BM25 HTTP 검색도 생략합니다. 실험실은 기동 시 실제 검색에 사용할 Kiwi로
  `안녕하세요`를 한 번 토큰화합니다. 이 로컬 워밍업 시간은 기동 시간에 포함되며, 새 대화를 열 때는 반복하지 않습니다.
  네트워크 요청 시간은 왕복·응답 처리까지 포함한 Core 측 경과 시간이며, 공급자의 순수 추론 시간이나
  Qdrant 서버 내부 검색 시간은 아닙니다. 계측은 기존 호출을 감싸므로 API나 검색을 추가로 호출하지 않습니다.
  하위 구간은 Retrieval 전체에 포함되며, 나머지 근거 선택·관찰 처리 등의 시간으로 합계에 차이가 날 수 있습니다.
  Hybrid의 Dense·BM25 분기는 병렬 실행하므로 하위 시간을 단순히 더하면 전체 검색 시간보다 클 수 있습니다.
  검색 생략·불가에서는 해당 방식의 하위 구간도 생략·불가로 표시하고, 임베딩 실패로 검색을 시작하지 못하면
  Qdrant는 미실행으로 표시합니다. 세부 계측 전의 완료 기록은 미측정으로 표시합니다.
- Generation: 답변 생성기를 열어 텍스트를 읽고 스트림을 정리할 때까지. 프롬프트 준비·응답 대기·
  텍스트 수신과 내부 큐 대기가 포함되므로 공급자의 순수 추론 시간은 아닙니다.
- 전체 경과와 첫 답변까지의 시간은 실행 시작 기준입니다. 단계별 소요 시간과 구분합니다.
  Routing·Rewriting은 Retrieval이나 Generation에 합산하지 않습니다. 각 단계의 요청·응답 시간에는
  네트워크 왕복과 처리 시간이 포함됩니다. 사전 collection 확인 등으로 네 단계의 합과 전체 시간에는 차이가 날 수 있습니다.

검색 생략·검색 불가·미실행은 소요 시간 0초로 표시하지 않습니다. 오류·취소에서는 해당 상태와
중단 시점의 시간을 유지합니다. 브라우저가 먼저 연결을 끊어 서버 종료 기록을 받지 못하면
시간을 추정값으로 표시하고 JSONL의 `client_elapsed_ms`에 남깁니다. 기록 상한으로 잘린 실행은
일부 시간 정보도 없을 수 있습니다. 이전 실행 선택·새 실행·페이지 종료 시 타이머를 함께 정리합니다.

### 대화 수명

Core 프로세스의 랩 전용 메모리 세션은 기존 `DialogueHistory`를 사용합니다.
최근 8개 메시지만 다음 호출에 전달하며 현재 질문은 별도로 넘깁니다.
정상 응답 전송이 끝난 답변만 이력에 넣습니다. 이는 서버 전송 완료 기준이며 사용자 청취·열람
완료를 의미하지 않습니다. 실패·취소된 부분 답변은 완료된 assistant 이력에 넣지 않습니다.
작품 변경·새 대화는 기존 실험 세션을 종료합니다. Audio WebSocket 세션과는 별도입니다.

기본 한도는 다음과 같습니다. `runtime.py`의 `LabLimits`에서 관리합니다.

| 항목 | 한도 |
| --- | --- |
| 비활동 세션 | 30분 후 만료, 주기적으로 정리 |
| 전체 메모리 세션 | 50개 |
| 세션별 / 전체 동시 실행 | 1개 / 4개 |
| 질문 / 생성 답변 | 2,000자 / 12,000자 |
| 한 번의 RAG 실행 | 최대 120초 |
| 연결 자료 조회 | 작품당 최대 500청크, 초과 시 오류 |
| 브라우저 상세 기록 | 최근 20개 실행, 총 5 MiB |

실행 중단·페이지 종료·연결 끊김은 진행 task와 공급자 스트림을 정리합니다.
완료 이벤트의 전송이 끝날 때까지 활성 실행 슬롯을 유지하고, 늦은 중단 요청은 run ID로 구분합니다.

상세 실행 기록은 서버 파일이나 DB에 자동 저장하지 않습니다. 서버에는 진행 요청의 제한된
큐만 있고 브라우저가 턴별 입력 history·설정·검색 근거·실제 프롬프트·답변·시간을 보관합니다.
상한에 도달하면 오래된 브라우저 기록을 제거하며, 한 실행이 상한을 넘으면 표시 후 중단합니다.
서버의 최근 대화 이력과 브라우저의 보관 기록은 서로 다른 범위입니다.
다운로드하지 않은 기록은 새로고침·탭 종료 때 사라집니다.

## 코드 경계

- `api.py`: 전용 HTTP 계약과 NDJSON 스트리밍. 기존 `api/events.py`를 변경하지 않습니다.
- `runtime.py`: 세션·턴·history·취소·공유 HTTP 클라이언트 수명. 서비스는 상위 `rag/runtime.py`의
  `build_rag_service()`로 조립하고 프리셋과 관찰자는 실행마다 따로 주입합니다.
  실험실 세션은 동일한 `KiwiTextProcessor`를 공유합니다. 정식 RAG는 BM25·Hybrid 모드에서 자체 프로세서를 한 번 워밍업합니다.
- 상위 `rag/`: 실제 어댑터와 검색·판단·생성 로직을 재사용합니다. 공통 모듈에서 `lab/`을 import하지 않습니다.
- `main.py`: 실험실 라우터·수명을 연결합니다. 정식 음성 경로는 별도의 `open_rag()` 인스턴스를 사용합니다.

Core용 `open_rag()`도 같은 공통 조립 함수를 사용합니다. `open_rag()`는 기준선 설정 검증과
클라이언트 생성·collection 검사·종료를 담당하고, 실험실은 기존 클라이언트를 공유하며
상태 조회·실행 전에 collection을 확인합니다. Core 연동은 [인수 문서](../../../../../../docs/rag-core-handoff.md)를 참고합니다.

실행 POST의 `retrieval_mode`는 `dense`(기본값), `bm25`, `hybrid` 중 하나이며
`preset=baseline|conditional`과 독립적입니다. 선택적인 `search_scope`는 `room` 또는 `corpus`입니다.
생략하거나 null이면 서버 설정을 상속하며, 빈 문자열·다른 값은 422로 거절합니다.
실행별 `rerank_enabled`는 boolean이며 생략하면 false입니다.
선택적인 `final_k`는 1 이상의 정수입니다. Dense·BM25는 해당 분기의 후보 수, Hybrid는 두 분기 후보 수 중 큰 값까지 허용합니다.
재정렬을 켜면 재정렬 후보 수도 상한에 적용됩니다. 명시한 값이 범위를 벗어나면 422를 반환합니다.
실행별 `prompt_mode`는 `zero_shot`(기본값) 또는 `few_shot`입니다. 선택값과 지침 해시는
`run_started.settings.prompt_mode`와 `run_started.prompt_sha256.answer`에 기록됩니다.
서버는 실행별 `RagSettings` 사본에 선택값을 적용하고 `public_settings`와 `run_started`에 실제 값을 남깁니다.
실행 POST는 `run_started`, 단계별 관찰 이벤트, `text_delta`, 종료 이벤트를 한 스트림으로
보냅니다. 모든 이벤트에는 `run_id`, 실행 내 순번 `seq`, `type`, `data`와 서버의 실행 시작부터
이벤트 생성까지의 `elapsed_ms`가 있습니다. `stage_started`와 `stage_finished`는
`data.stage`(`routing`, `rewriting`, `retrieval`, `embedding`, `dense_search`, `bm25_tokenization`,
`bm25_search`, `fusion`, `reranking`, `generation`)를 식별하며, 종료 이벤트에는 단계 상태와
`duration_ms`가 있습니다. 실행 종료 이벤트의 `data.timings`에도 단계 시간을 보존하므로
취소 시 대기 이벤트를 버려도 측정값을 확인할 수 있습니다. 질의 재작성 프롬프트는 Generation 시작이 아닙니다.
`run_finished`, `run_error`, `run_cancelled`를 구분하고 정상 종료 후 HTTP EOF까지 읽습니다.
`retrieval_branch`는 각 분기의 후보·원점수, `retrieval_fusion`은 RRF 결과,
`bm25_query`는 실제 토큰화 질의를 기록합니다. JSONL은 검색 방식과 이 이벤트를 보존하며
검색 방식 필드가 없는 과거 기록은 Dense로 표시합니다.
검색 범위는 서버가 기록한 실행 설정을 우선 표시하고, 없으면 Retrieval 범위 또는 요청 당시 선택값을 사용합니다.
어디에도 범위가 없는 과거 기록은 `검색 범위 미기록`으로 표시하며 현재 드롭다운으로 추정하지 않습니다.
JSONL에는 요청 시 선택한 `search_scope`와 실제 적용 설정이 모두 보존됩니다.

## 검증과 배포

대역 기반 검사와 실제 연결 검사는 [RAG 테스트 안내](../tests/README.md)를 따릅니다.
Web은 `node apps/web/tests/rag-lab.test.mjs`와 `npm --prefix apps/web run build`로 확인합니다.
시나리오 실행 성공은 답변 품질에 대한 자동 합격 판정이 아닙니다.
실제 랩 검사는 `RAG_RUN_LAB_LIVE_TESTS=1`로 선택하며 `RAG_LAB_RETRIEVAL_MODE=bm25|hybrid|dense`로
검사 방식을 지정합니다(기본 Dense). Jev 키가 없으면 기준 프리셋으로 실행합니다.

Qdrant가 기본 서비스에 포함되어 기존 CD의 `docker compose build --provenance=false`와
`docker compose up -d --wait` 명령으로 함께 실행됩니다. 배포 서버에는 RAG API 설정과
collection이 준비되어 있어야 하며, Qdrant 기동만으로 색인이 생성되지는 않습니다.
또한 실행 중인 `data/qdrant/`를 Git으로 추적하면 DB 파일 변경이 배포 스크립트의
깨끗한 작업 트리 검사와 충돌할 수 있습니다. 이 저장·배포 정책은 별도로 맞춥니다.
