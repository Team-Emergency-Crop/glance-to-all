# RAG 시나리오 일괄 평가

질문과 정답 근거를 구조화한 데이터로 검색·질의 재작성을 평가하고, 저장된 결과를 재채점한다.
현재 실행 모드는 모두 답변을 생성하지 않는다.
기본값은 기존 65문항이며, `--cases`로 독립 질문 208개인 `scenario_cases_v2.json`을 선택할 수 있다.
Core 환경을 사용하며 Web·Vision·lab 서버 기동은 필요하지 않다. 실제 실행에는 Qdrant와
선택한 검색·재작성·판단 API 설정이 필요하다. 진행 표시에는 Core 환경의 tqdm을 사용한다.

## 구성

- cases.py: 평가 데이터·KB 해시·근거 청크·작품/전시실 검증.
- runner.py: 공통 검색기/RetrievalWorkflow 호출, 독립 질문 실행, 원시 기록.
- metrics.py: 문서 순위 지표와 실제 청크의 AND/OR 근거 충족 계산.
- __main__.py: validate / run / score CLI.
- data/scenario_cases.json: 65개 질문, 선행 조건, 정답 근거, 답변 검토 기준.
- data/scenario_cases_v2.json: 작품별 16개·총 208개 독립 질문과 문서 단위 관련도·AND/OR 근거 그룹.
- ../tests/test_evaluation*.py: 외부 API 없는 계산·실행·CLI 검사. 아래 명령으로 수동 실행한다.
- [실험 보고서](docs/rag-evaluation-report-2026-11-13.md): 여섯 조합의 지표·목표 달성 여부·검색 지연 비교.

정답 근거와 기대 답변은 모델에 전달하지 않는다. 일반 RAG와 lab은 평가 모듈을 import하지 않는다.
검색 전용과 운영 생성기는 runtime.py의 build_retriever를 공유한다. 재작성 평가는
운영 RagService와 같은 RetrievalWorkflow를 사용하되 답변 생성기를 조립하거나 호출하지 않는다.

## 검색 방식·검색 여부·질의 재작성 설정

`run`의 아래 세 설정은 서로 다른 역할이다. 검색 방식과 재작성 여부를 함께 선택할 수 있지만,
**현재 `retrieval` 모드는 `always/off`만 지원**한다. 재작성·조건부 검색은 `dialogue`에서 사용한다.

| 옵션 | 선택값 | CLI 기본값 | 의미 |
| --- | --- | --- | --- |
| `--mode` | `retrieval`, `dialogue` | 필수 지정 | 원질문 검색 또는 판단·재작성을 포함한 검색 평가. 두 모드 모두 답변 생성 없음 |
| `--retrieval-mode` | `dense`, `bm25`, `hybrid` | `dense` | 어떤 검색 방식을 사용하는가 |
| `--retrieval-policy` | `always`, `conditional` | `always` | 항상 검색하거나 Jev 판단에 따라 검색을 생략할 것인가 |
| `--rewrite-mode` | `off`, `always`, `conditional` | `off` | 원질문을 사용하거나, 검색할 때 항상/조건부로 질의를 재작성할 것인가 |

위 세 정책·방식은 CLI 값으로 덮어쓴다. 옵션을 생략해도 CLI 기본값을 사용하므로,
`.env`에 `RAG_RETRIEVAL_MODE=hybrid`나 `RAG_REWRITE_MODE=conditional`만 적어서는 평가 설정이 바뀌지 않는다.
평가에서는 옵션을 명시하고 결과 manifest의 `settings`로 적용값을 확인한다.
환경변수 자체의 형식·폐기 설정 검증은 먼저 수행되므로 잘못된 설정을 CLI로 우회할 수는 없다.

| 실행 목적 | 옵션 조합 | 실행되는 모델 단계 |
| --- | --- | --- |
| 검색기 자체 비교 | `--mode retrieval --retrieval-policy always --rewrite-mode off` | Dense/Hybrid의 질의 임베딩만; 답변 생성·Jev·재작성 없음 |
| 문맥을 받는 검색 기준선 | `--mode dialogue --retrieval-policy always --rewrite-mode off` | 검색만 실행 |
| 항상 재작성의 영향 비교 | `--mode dialogue --retrieval-policy always --rewrite-mode always` | 질의 재작성·검색; Jev 없음 |
| 조건부 재작성의 영향 비교 | `--mode dialogue --retrieval-policy always --rewrite-mode conditional` | Jev 판단·필요 시 재작성·검색 |
| 검색 생략 정책까지 평가 | `--mode dialogue --retrieval-policy conditional --rewrite-mode conditional` | Jev 판단·필요 시 검색/재작성 |

`always/conditional`은 재작성 여부만 조건부로 판단하고 검색은 항상 수행한다.
검색 방식과 재작성 효과를 비교할 때는 `--retrieval-policy always`를 유지하고
`--rewrite-mode off/always/conditional`을 바꾸면 된다. 검색 자체가 생략되면 재작성도 생략한다.

**현재 `dialogue`는 이름을 유지한 재작성 기반 Retrieval 평가 모드**다.
작품 문맥·질문으로 판단/재작성을 수행한 뒤 검색 결과를 기록하며 답변 생성·사전 해설은 실행하지 않는다.
`--rewrite-mode off`도 비교 기준선으로 허용한다. 재작성을 켜려면 `always` 또는 `conditional`을 명시해야 한다.
`retrieval`은 기존 원질문 기준선으로 `always/off`만 허용한다.

현재 모드는 고정 작품 문맥과 빈 history를 사용한다. v2는 `setup=[]`이므로 바로 실행할 수 있다.
기존 v1처럼 초기 해설·선행 질문을 요구하는 데이터는 새 `dialogue`에서 **실행 전에 거절**한다.
선행 답변을 새로 생성하거나 정답 라벨을 history에 넣지 않는다. 기본 파일은 v1이므로
새 `dialogue` 실행에는 아래처럼 `--cases`로 v2를 명시한다.

v2에서 조건부 재작성을 사용하는 예시:

```bash
uv run --project apps/core --locked --env-file apps/core/.env \
  env RAG_QDRANT_URL=http://127.0.0.1:6333 \
  python -m glance_core.rag.evaluation run \
  --mode dialogue --retrieval-mode hybrid \
  --retrieval-policy always --rewrite-mode conditional \
  --cases apps/core/src/glance_core/rag/evaluation/data/scenario_cases_v2.json \
  --output data/artifacts/knowledge-index/v2-hybrid-rewrite-conditional.jsonl \
  --report data/artifacts/knowledge-index/v2-hybrid-rewrite-conditional-summary.json
```

`--rewrite-mode off` 또는 `always`로 비교할 때는 출력 파일명도 각각 바꾼다.
v2는 모든 질문의 `setup=[]`이므로 `dialogue`에서도 선행 해설·이전 답변 없이 독립 실행한다.
재작성기는 현재 작품과 질문을 참고할 수 있지만, 실행기가 새로운 대화 이력을 만들어 넣지는 않는다.

### 환경변수로 조절하는 항목

다음 설정은 CLI에 대응 옵션이 없으며 `apps/core/.env` 또는 실행 환경에서 지정한다.

| 환경변수 | 코드 기본값 | 용도 |
| --- | --- | --- |
| `RAG_DENSE_CANDIDATES` | `20` | Dense 후보 청크 수 |
| `RAG_BM25_CANDIDATES` | `20` | BM25 후보 청크 수 |
| `RAG_FINAL_K` | `5` | 최종 근거 청크 수 |
| `RAG_RRF_K` | `2` | Hybrid 순위 결합 상수 |
| `RAG_MIN_DECISION_CONFIDENCE` | `0.7` | 조건부 검색·재작성의 생략을 허용하는 판단 confidence |
| `RAG_TIMEOUT_SECONDS` | `30` | 개별 외부 단계의 시간 제한 |
| `RAG_EMBEDDING_MODEL`, `RAG_EMBEDDING_DIMENSIONS` | `text-embedding-3-small`, `1536` | 질의 임베딩 설정. 문서 색인과 일치해야 함 |
| `RAG_REWRITE_MODEL` | `gpt-6-luna` | 질의 재작성 모델 |
| `RAG_DECISION_MODEL` | `jev-1.14.0` | 조건부 정책 판단 모델 |

Dense/Hybrid에는 `RAG_EMBEDDING_API_KEY`가 필요하다.
`dialogue`에서 재작성 모드가 `always` 또는 `conditional`일 때만 `RAG_LLM_API_KEY`가 필요하다.
검색 또는 재작성 정책 중 하나라도 `conditional`이면 `RAG_DECISION_API_KEY`도 필요하다.
재작성은 `RAG_LLM_API_KEY`를 사용하지만 답변 생성은 호출하지 않는다.
`always/off/BM25` 조합은 임베딩·LLM·판단 키 없이 실행할 수 있다.
`RAG_LLM_MODEL`은 이번 평가에서 호출하지 않으며, 실제 재작성 모델은 `RAG_REWRITE_MODEL`이다. `RAG_RERANK_ENABLED=true`는 현재 평가에서 지원하지 않는다.
턴 전체 제한은 별도 CLI 옵션 `--turn-timeout`(기본 120초)으로 지정한다.

## 208개 독립 질문으로 평가하기

v2는 `gta-evaluation-cases-v2` 스키마와 `annotation_unit=parent_document`를 사용한다.
질문은 관람 상황을 가정해 작성한 합성 자료이며, 실제 관람객 발화 수집 자료나 전문가 검토 완료본은 아니다.
기존 65문항 파일과 실행 결과는 변경하지 않는다.

| 답변 가능성 | 문항 수 | 공식 검색 순위 평균 |
| --- | ---: | --- |
| 완전 | 115 | 포함 |
| 명시적 미상 | 2 | 포함 |
| 부분 | 52 | 제외; 확인 가능한 하위 사실의 문서 라벨 보존 |
| 근거 없음 | 39 | 제외; 직접 정답 문서 없음 |

모든 질문의 `setup`은 빈 배열이다. 검색 전용 실행에서는 원질문을 그대로 사용하고
이전 대화·자동 해설·생성 모델·재작성 호출 없이 현재 작품의 전시실 범위에서 검색한다.
작품명이나 정답 내용을 검색 질의에 자동으로 덧붙이지 않는다. 비교할 때 동일 KB·질문·설정을 사용한다.
`dialogue`를 명시하면 작품 문맥을 이용한 판단·재작성을 설정할 수 있으며, 역시 답변은 생성하지 않는다.

- `qrels`: 문서별 관련도 2(직접 근거)와 1(보완 근거).
- `gold_document_groups`: 필수 문서 그룹. 그룹 사이는 AND, 그룹의 대체 경로 사이는 OR이며 경로 안의 문서는 모두 필요하다.
- `document_references`: 문서 제목·유형·본문 해시·작품/전시실 연결. 같은 제목의 문서도 ID로 구분한다.
- `gold_groups`와 `references`: 청크 정답을 임의로 만들지 않으므로 비워 둔다.

v2의 Recall@5·MRR@10·nDCG@10은 기존과 같은 부모 문서 순위를 사용한다.
문서 그룹 충족은 별도의 `all_documents_hit_at_10`·`final_documents_complete`로 확인한다.
**청크 단위 `all_evidence_hit_at_10`·`final_evidence_complete`는 v2에서 미측정(`null`)**이다.
문서가 검색됐다고 정답 구간까지 검색됐다고 간주하지 않으며, 기존 13개 다중 근거 질문의 점수와 직접 비교하지 않는다.
문서 그룹 지표도 공식 검색 대상에 대해 계산하며 부분·근거 없음 문항은 평균에서 제외한다.

저장소 루트에서 자료를 확인하고 새 파일명으로 실행한다. 아래 명령은 사용 예시다.
Qdrant가 실행되어 있어야 한다. 로컬 Compose를 사용하는 경우 `docker compose up -d qdrant`로 준비한다.
호스트의 uv 실행에서는 컨테이너 전용 이름인 `qdrant` 대신 공개 포트 주소를 사용한다.
아래 `env RAG_QDRANT_URL=...`는 `.env` 파일을 바꾸지 않고 이번 실행의 주소만 지정한다.
6333 이외의 포트나 원격 DB를 사용하면 실제 접속 주소로 바꾼다.

```bash
uv run --project apps/core --locked python -m glance_core.rag.evaluation validate \
  --cases apps/core/src/glance_core/rag/evaluation/data/scenario_cases_v2.json

uv run --project apps/core --locked --env-file apps/core/.env \
  env RAG_QDRANT_URL=http://127.0.0.1:6333 \
  python -m glance_core.rag.evaluation run --mode retrieval --retrieval-mode hybrid \
  --cases apps/core/src/glance_core/rag/evaluation/data/scenario_cases_v2.json \
  --output data/artifacts/knowledge-index/v2-hybrid.jsonl \
  --report data/artifacts/knowledge-index/v2-hybrid-summary.json

uv run --project apps/core --locked python -m glance_core.rag.evaluation score \
  --cases apps/core/src/glance_core/rag/evaluation/data/scenario_cases_v2.json \
  --input data/artifacts/knowledge-index/v2-hybrid.jsonl \
  --output data/artifacts/knowledge-index/v2-hybrid-rescored.json
```

`score`에서도 실행에 사용한 v2 파일을 지정해야 한다. `--case-id S05-07`처럼 일부만 선택할 수 있다.
입력 KB의 해시가 달라지면 정답 문서·답변 가능 상태를 재검토하고 평가셋 버전도 갱신한다.
현재 지표는 미등재 문서를 관련도 0으로 계산하므로, 새로 발견한 유효 근거는 공통 라벨에 반영한 뒤 비교한다.

## 실행 진행 표시

`run`은 tqdm으로 준비 상태, 현재 질문 ID, 처리한 질문 수와 정상 완료/기타 결과 수를 표시한다.
진행률의 전체 개수는 선택한 평가 대상 수이며, 전체 v2 실행은 208개다.
실패·timeout·전제 미충족도 결과 행을 저장한 후 처리 수에 포함한다. 100%는 모든 질문을 처리했다는 뜻이며
답변 품질 합격이나 모든 요청의 성공을 뜻하지 않는다. 선행 대화는 별도 질문 개수로 더하지 않는다.

진행 표시는 stderr에 출력하며 stdout의 요약 JSON과 결과 JSONL에는 섞이지 않는다.
stderr가 터미널이 아니면 자동으로 숨기고 `--no-progress`로 명시적으로 끌 수 있다.
취소·초기화 실패 때도 진행바를 닫으며, 중단한 질문을 완료 처리하지 않는다.

## 로컬 자료 검증

아래 명령은 저장소 루트에서 실행한다. validate와 score는 환경변수·API 키를 읽거나
네트워크 요청을 하지 않는다. 설치된 Core 환경이 있으면 uv 대신
apps/core/.venv/bin/python을 사용할 수 있다.

```bash
uv run --project apps/core --locked python -m glance_core.rag.evaluation validate
```

기본 청크 파일은 data/artifacts/knowledge-index/chunks.jsonl이다.
--cases와 --chunks로 위치를 바꿀 수 있다. KB 해시가 다르면 실행하지 않는다.
KB 변경 시 정답 문서·청크·답변 가능 여부를 검토하고 데이터 버전과 해시를 함께 갱신한다.

## 검색 기준선 실행

```bash
uv run --project apps/core --locked --env-file apps/core/.env \
  env RAG_QDRANT_URL=http://127.0.0.1:6333 \
  python -m glance_core.rag.evaluation run \
  --mode retrieval --retrieval-mode dense \
  --output data/artifacts/knowledge-index/eval-dense.jsonl \
  --report data/artifacts/knowledge-index/eval-dense-summary.json
```

--retrieval-mode를 bm25 또는 hybrid로 바꾸면 같은 평가셋을 비교할 수 있다.
매 실행은 새 출력 파일명을 사용한다. 부모 디렉터리는 미리 존재해야 하며 기존 파일을 덮어쓰지 않는다.
한 실행은 한 설정을 고정한다. --case-id S07-E1처럼 일부만 선택할 수 있고 옵션을 반복해 여러 개를 지정한다.

retrieval 모드는 빈 history·원질문·always/off를 사용하며 LLM·Jev·사전 해설을 호출하지 않는다.
Dense/Hybrid는 질의 임베딩 키, BM25는 준비된 native BM25 색인이 필요하다.
기본은 65개를 모두 검색하되 공식 지표의 기본 분모는 34개이며, 제외 사례도 원시 기록에 남는다.
부분 답변 사례의 검색 결과를 저장했다고 답변 품질까지 평가한 것은 아니다.
후보 수·최종 K·모델 등은 RAG_* 설정을 사용하고 실행 manifest에 기록한다. 재정렬은 지원하지 않는다.

기동 시 collection 계약과 전체 청크의 ID·본문·임베딩 입력 해시·메타데이터를 로컬 corpus와
대조한다. DB에는 쓰지 않는다. 실행 중 반환 근거도 다시 대조한다. 실행 중 색인 변경은 피한다.

## 재작성 기반 Retrieval 실행과 기록

위 `dialogue` 예시에서 `--rewrite-mode`만 바꾸어 비교한다. 검색은 항상 수행하도록
`--retrieval-policy always`를 유지하면 재작성의 영향을 분리하기 쉽다. 같은 KB·질문·작품 문맥·후보 예산·
최종 K를 사용하고 출력 파일명은 실행마다 다르게 정한다. 재정렬은 현재 지원하지 않는다.

새 결과에는 다음을 기록한다.

- `question`·`original_query`: 원질문.
- `rewritten_query`: 실제 재작성 문자열. 재작성 생략 시 null, 빈 재작성은 원질문으로 검색한다.
- `retrieval_query`: 검색에 적용한 질의. 검색 생략·불가이면 null.
- `candidates`·`final_evidence`: 검색 후보와 최종 생성 입력에 해당하는 근거. 실제 답변 생성에는 전달하지 않는다.
- `events`: 판단·재작성·검색의 실제 관찰 결과와 단계 시간. 정답 라벨은 모델 입력에 넣지 않는다.
- `answer=null`, `answer_generation=false`, `first_text_ms=null`: 답변과 첫 답변 토큰 시간은 미생성·미측정이다.
- `elapsed_ms`: 해당 질문의 판단·재작성·전시실 조회·검색·결과 처리 시간. 답변 생성 시간과 기동 시 corpus 검사는 포함하지 않는다.

진행 중 답변 텍스트가 없어도 정상 검색 완료로 처리한다. 검색 결과 없음은 `empty`,
조건부 검색 생략은 `not_requested`다. 재작성·검색 오류와 시간 초과는 실패로 기록하고 다음 질문을 처리한다.
질문 전체 제한은 `--turn-timeout`(기본 120초)이며 취소·중단된 질문을 완료로 집계하지 않는다.

Manifest의 `answer_generation=false`, `history_policy=empty`, `intro_policy=disabled`와
`mode_semantics=rewrite_retrieval_only`로 새 `dialogue`의 실행 의미를 표시한다.
`retrieval`은 `mode_semantics=raw_retrieval_only`다. 순위 지표 계산은 기존 방식을 유지한다.

기존 2026-11-13 보고서는 **답변 생성과 선행 대화 재현을 포함한 이전 실행 결과**다.
그 원시 기록·보고서는 수정하지 않으며 `score`로 계속 재채점할 수 있다.
새 실행의 지연·history 조건과 과거 결과를 동일 조건의 실험으로 비교하지 않는다.

## 저장된 결과 재채점

```bash
uv run --project apps/core --locked python -m glance_core.rag.evaluation score \
  --input data/artifacts/knowledge-index/eval-dense.jsonl \
  --output data/artifacts/knowledge-index/eval-dense-rescored.json
```

네트워크와 원천 청크 파일 없이 평가 JSON과 원시 결과로 계산한다.
dataset/corpus 해시, run ID, 중복·예상 밖 사례를 검증한다. 중단되어 사례가 빠졌으면
complete=false와 missing_case_ids를 반환한다. 손상된 JSONL 행은 무시하지 않고 오류로 알린다.
complete는 모든 대상의 결과 행이 있다는 뜻이며 전부 성공했다는 뜻은 아니다.
score는 모든 행이 있으면 0, 누락이 있으면 2로 종료한다. 오류 수는 summary를 확인한다.

- Recall@5·MRR@10: 최초 등장 순서로 중복 제거한 부모 문서, 관련도 2 기준.
- nDCG@10: 관련도 0/1/2, gain=2^rel−1. 전체 정답 라벨의 이상 순위를 사용.
- All-Evidence Hit@10: 대상 13개에서 상위 10개 부모에 속한 반환 청크의
  chunk ID·부모 ID·본문 해시로 필수 사실의 AND/OR 조건을 확인.
- final_evidence_complete: 실제 최종 5청크의 근거 충족을 별도로 진단.
- 부분·근거 없음·명확화·재표현과 실행 실패는 검색 평균에서 제외하고 분모·제외 수를 표시.

조건부 검색 생략은 not_requested로 남기며 검색 대상 질문의 검색 점수는 0이다.
history에 이미 답이 있어서 생략한 경우도 있으므로 이것만으로 답변 오류라고 판단하지 않는다.
유형·작품·답변 가능 상태별 집계와 원시 질문·history·후보·최종 근거·프롬프트·답변·시간을 함께 본다.
새 실행의 지연은 질문별 재작성·검색 처리 시간이며 음성 E2E 지연이 아니다.
과거 생성 포함 실행의 선행 턴 기록은 기존 steps에 보존한다.

보고서 review_rubric에는 기대 동작과 근거를 보존한다. 새 실행의 답변 품질은
`answer_quality=not_applicable; answer generation disabled`로 표시한다.
과거 생성 포함 기록의 답변 검토 상태는 유지하며, 검색 지표를 답변의 사실성 점수로 읽지 않는다.

## 검증

```bash
uv run --project apps/core --locked python -m unittest discover \
  -s apps/core/src/glance_core/rag/tests -p 'test_evaluation*.py' -v
```

계산은 고정 순위로, 실행 경로는 대역·HTTP MockTransport로 검사한다.
로컬 corpus가 없으면 해당 파일 검증 두 건만 skip한다. 이 단위 테스트는 실제 공급자나 Qdrant를 호출하지 않는다.
실제 지표·답변 품질은 run으로 별도 측정해야 한다.
