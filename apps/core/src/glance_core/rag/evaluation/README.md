# RAG 검색·생성 평가

이 문서는 2026-11-17에 합의한 **312문항·청크 단위 Retrieval 평가 기준**이다.
이전 평가 설계·데이터셋·결과는 새 평가의 기준으로 사용하지 않는다.

평가 목적은 질문에 유용한 청크를 올바른 순서로 검색하고, 필요한 근거 조합을 확보하는 능력을 측정하는 것이다.
검색 평가의 `run`과 `score`는 검색 품질만 측정한다. [생성 비교](#검색을-고정한-generation-비교)는 저장된 검색 결과를 입력으로 사용한다.

**현재 상태:** [scenrio_cases_v2.json](data/scenrio_cases_v2.json)에 312문항과 청크 라벨·근거 조합을 작성하고
질문·근거 교차 검토 및 로컬 KB 대조를 수행했다. 청크 단위 채점, T5 고정 history,
공통 검색어 재사용을 구현하고 외부 서비스 없는 검증을 완료했다.
실제 검색 실험은 [실행 방법](#8-실행-방법)에 따라 별도로 수행한다. 답변 생성은 호출하지 않는다.

`--search-scope room|corpus`로 검색 범위를 선택한다. `validate.sh`는 기본적으로 전시실 범위,
`validate_kb.sh`는 전체 KB 범위에서 Dense·BM25·Hybrid를 각각 실행한다.
범위 비교에는 [scenario_cases_v2_corpus.json](data/scenario_cases_v2_corpus.json)을 사용한다.
두 셸의 기본값이며, Python CLI를 직접 실행할 때는 `--cases`로 지정한다.
이 파일은 질문별 전체 460청크를 판정했으므로 room/corpus 양쪽에서 채점할 수 있다.
기본 파일인 `scenrio_cases_v2.json`은 보존한 전시실 라벨이며, 이를 corpus에서 사용하면 라벨 부족으로 품질 지표가 N/A다.
미판정 청크를 0으로 간주하지 않는다.

실행 결과: [2026-11-17 공통 검색어 기반 Dense·BM25·Hybrid 비교 보고서](docs/rag-evaluation-report-2026-11-17.md).
전체 KB 실행 결과: [2026-11-18 corpus Dense·BM25·Hybrid 비교 보고서](docs/rag-evaluation-report-2026-11-18.md).

## 한 Core 세션에서 네 작품 관람하기

`visit`은 [15문항 시나리오](data/visit_scenario_4_artworks.json)의 동종 → 보살상 → 혜근 → 아테나 → 동종 재방문을 실행한다. 한 WebSocket 연결을 유지하고 Core의 프레임 HTTP 경로로 작품을 관측한다. 사용자 질문은 발화 시작, PCM, 발화 종료 순서로 제출한다. 클라이언트는 WAV의 턴 ID·순서·개수를 확인한 뒤 재생 완료를 통지한다. 작품 확정, 자동 해설 시작·재방문, 고정 해설 사용, 턴 생성, 최근 8메시지의 선택은 실제 Core 코드가 결정한다.

저장소 루트에서 다음 명령으로 **외부 연결 없이** 회귀 테스트를 실행한다. Core 경로에 대역을 주입한 시나리오와, 실제 RAG 서비스를 조립하되 모델·DB의 HTTP 응답을 모의한 CLI 검사가 포함돼 있다.

```bash
uv run --project apps/core --locked python -m unittest discover -s apps/core/tests -p test_visit_scenario.py -v
```

**실제 검색·생성**을 호스트에서 실행할 때는 Compose의 Qdrant가 떠 있어야 한다. 아래 예시는 기본 공개 포트 6333을 사용한다. `QDRANT_PORT`를 변경했다면 해당 포트로 바꾼다. 컨테이너용 `apps/core/.env`에 있는 `qdrant:6333`은 그대로 두고 평가 프로세스에만 호스트 주소를 지정한다. 두 실행의 출력은 각각 새 JSONL 경로로 지정한다.

```bash
docker compose up -d qdrant
uv run --project apps/core --locked --env-file apps/core/.env \
  env RAG_QDRANT_URL=http://127.0.0.1:6333 python -m glance_core.rag.evaluation visit \
  --output data/artifacts/knowledge-index/visit-core.jsonl

uv run --project apps/core --locked --env-file apps/core/.env \
  env RAG_QDRANT_URL=http://127.0.0.1:6333 RAG_RETRIEVAL_POLICY=conditional RAG_REWRITE_MODE=conditional \
  python -m glance_core.rag.evaluation visit \
  --search-scope corpus --retrieval-mode hybrid --final-k 10 --rerank \
  --output data/artifacts/knowledge-index/visit-corpus-rerank-conditional.jsonl
```

첫 실행은 Core 답변 서비스의 환경 설정과 호출 인자를 따른다. 두 번째 실행은 평가 어댑터에서 턴별 재정렬을 켜므로 `RAG_RERANKER_API_KEY`가 필요하다. `--final-k`는 고정 작품 설명 외의 추가 근거 상한이다. 운영 정책대로 사전 해설 적중·검색 생략·빈 후보에서는 재정렬을 호출하지 않는다. 두 실행 모두 Vision 관측, STT 전사, TTS 오디오와 기기 재생은 모의한다. 기록된 시간에는 실기기 인식·청취 지연이 포함되지 않는다.

두 번째 명령은 Core 코드와 공유 환경 예시의 기본 정책인 조건부 검색·조건부 재작성을 명시한다. Jev가 현재 질문·작품·최근 대화를 받아 각 작업이 필요한지 판단하므로 `RAG_DECISION_API_KEY`가 필요하다. 실제 배포와 동일한 구성을 비교할 때는 배포에 적용된 설정을 사용한다. 결과 첫 행의 `settings.retrieval_policy`·`settings.rewrite_mode`, 질문별 `decision`(판단·사유), `rewrite`(적용 여부), `retrieval.query`(실제 검색어)를 함께 확인한다.

각 턴에서 `context`는 Core가 RAG에 넘긴 실제 질문·작품·이력, `retrieval`은 검색 상태·검색어·고정/추가 근거, `sources`와 `answer`는 Core의 턴 기록이다. 사전 해설 적중 시에는 `auto_commentary`에 문안 버전이 남는다. `review`의 기대 사실·비교 작품 ID·KB v1 참고 청크는 검토 전용이며 모델 입력에서 제외한다. 다른 청크가 같은 사실을 입증할 수 있으므로 ID 일치만으로 답변의 정오를 판정하지 않는다.

선행 답변이 필요한 문항은 실제 답변의 단서를 확인한다. 단서가 없으면 `precondition_unmet`을 기록하고 해당 질문을 보내지 않는다. 중간 실패 시 완료 행을 보존하고 종료하며, 정상 종료 시 `summary`에 자동 해설·질문 수와 건너뛴 문항 ID가 남는다. `--explicit-references`는 다섯 비교 질문에 작품명을 명시한 변형을 사용한다. 각 실행은 자기 답변으로 이력을 쌓으므로 설정별 검색 효과만 비교하려면 저장된 턴의 문맥과 검색어도 함께 대조한다.

## 검색을 고정한 Generation 비교

저장소 루트에서 같은 검색 실행의 **원시 JSONL**을 두 실행에 지정한다. 아래는 11월 19일 v1 전시실 Hybrid의 312문항을 재사용하는 예다. 다른 결과를 사용할 때는 원본 실행과 같은 평가셋과 청크 파일을 `--cases`, `--chunks`로 지정한다. 필요한 외부 서비스는 `RAG_LLM_API_KEY`로 호출하는 답변 모델이며, 모델은 `RAG_LLM_MODEL`로 설정한다.

```bash
retrieval_run=data/artifacts/knowledge-index/evaluation-20261119-002434-wQ9Aw0/room-hybrid.jsonl
for prompt in zero_shot few_shot; do
  uv run --project apps/core --locked --env-file apps/core/.env \
    python -m glance_core.rag.evaluation generate \
    --retrieval-from "$retrieval_run" --prompt "$prompt" \
    --output "data/artifacts/knowledge-index/generation-$prompt.jsonl"
done
```

각 실행은 문항당 생성 요청 1회(전체 비교 624회)를 수행한다. 한 문항만 비교할 때는 두 실행에 같은 `--case-id S01-T1-01`을 붙인다. 이전 지침과 개정 지침을 비교할 때는 `--prompt` 대신 `--prompt-file`에 **전체 생성 지침**을 담은 UTF-8 파일을 지정한다.

모델에는 원질문, 작품, 고정 history, 원시 결과의 `final_evidence`를 저장된 순서대로 전달한다. 추가 검색이나 고정 작품 설명 재조회 없이 당시 입력 근거만 사용한다. T6도 검색 결과가 있으면 그대로 전달하며, 질문 유형과 정답 라벨은 모델 입력에서 제외한다.

첫 JSONL 행은 모델명·실제 지침과 해시·평가셋/KB 해시·검색 실행 ID와 파일 해시를 담은 manifest다. 이후 행에는 `case_id`, `question_type`, 실제 생성 `input`(질문·이력·순서가 보존된 근거 본문과 ID), `input_sha256`, `answer`, 상태, 첫 텍스트·전체 지연(ms)이 들어간다. 비교할 때 같은 `case_id`에서 `input_sha256`이 같은지 확인한다. 품질 채점은 후속 분석에서 수행한다.

출력은 새 파일에 문항마다 저장한다. 공급자 오류·시간 초과 문항은 `answer: null`과 오류 유형을 남기고 다음 문항으로 진행한다. 실패가 있으면 종료 코드는 2이며, 해당 ID만 새 출력 파일에 다시 실행할 수 있다.

Fast 지연을 비교할 때는 `RAG_GENERATION_SERVICE_TIER=fast`를 지정한다. 모델·프롬프트 해시·문항별 입력 해시가 같은 기존 결과와 `first_text_ms`, `elapsed_ms`를 비교한다. manifest의 `requested_service_tier`는 요청값이며 각 문항의 `served_service_tier`는 API가 완료 이벤트에서 보고한 값이다. 이전 기록이나 응답에 해당 값이 없으면 실제 처리 등급은 확인할 수 없다.

## 목차

1. [평가 범위와 공통 조건](#1-평가-범위와-공통-조건)
2. [테스트셋과 질문 유형](#2-테스트셋과-질문-유형)
3. [관련성 라벨과 정답 근거](#3-관련성-라벨과-정답-근거)
4. [평가 지표](#4-평가-지표)
5. [고정 문맥과 질의 재작성 비교](#5-고정-문맥과-질의-재작성-비교)
6. [질문 작성과 의미적 검증](#6-질문-작성과-의미적-검증)
7. [실험 기록과 결과 보고](#7-실험-기록과-결과-보고)
8. [실행 방법](#8-실행-방법)
9. [구현 구성과 로컬 검증](#9-구현-구성과-로컬-검증)

## 1. 평가 범위와 공통 조건

### 평가 대상

- Retrieval이 반환한 청크의 관련성과 순위.
- 질문의 필수 사실을 뒷받침하는 근거 조합의 확보 여부.
- 고정된 질문·작품 문맥·history를 사용한 질의 재작성의 검색 효과.
- 직접 근거가 없는 질문에서 대안 설명에 유용한 배경 청크의 검색 순위.

답변 작성, 답변의 정확성·환각·자연스러움, 대안 설명의 작성 품질, 초기 해설 생성,
생성 답변으로 만든 대화 이력, STT·TTS·음성 서비스 지연은 평가하지 않는다.
질의 재작성에 LLM을 사용하는 것은 답변 Generation 평가와 구분한다.

### 검색 결과의 평가 지점

검색·결합·재정렬이 끝난 **후보 순위에서 최종 5개로 자르기 전**을 평가한다.
재정렬을 사용하지 않는 실험에서는 검색·결합 직후의 순위를 사용한다.

- 순위 단위는 `chunk_id`다. 같은 ID가 중복 반환되면 최초 등장만 남긴다.
- 같은 부모 문서의 서로 다른 청크는 별개의 검색 결과로 유지한다.
- @5는 상위 5청크, @10은 상위 10청크를 뜻한다.
- 결과가 K개보다 적으면 실제 반환한 목록만 평가한다. 누락된 순위에 근거를 보충하지 않는다.
- 최종 5개 목록도 진단용으로 기록하되 주 지표의 평가 목록과 구분한다.
- All-Evidence Hit@10 성공이 최종 5개 입력의 근거 충족을 보장하지는 않는다.

### 공통 검색 조건

| 항목 | 기준 |
| --- | --- |
| 전시품 | 고정된 13개 전시품 |
| KB | 현재 기준 자료인 전처리 문서 327개·청크 460개를 해시와 함께 고정 |
| 검색 범위 | `room`: 선택된 전시품의 전시관·전시실 / `corpus`: 동일 컬렉션의 모든 청크 |
| 비교 검색 방식 | Dense, BM25, Hybrid |
| 검색 정책 | 모든 질문에서 검색 수행; 검색 생략 정책은 이번 비교에 포함하지 않음 |
| 후보 예산 | 현재 설정인 Dense 20청크, BM25 20청크, Hybrid는 두 결과 결합 |
| 결합·최종 선택 | 현재 RRF 상수 2, 최종 선택 5청크를 고정 |
| 재정렬 | 기본 비교에서는 비활성화. 도입 효과는 다른 조건을 고정한 별도 실험으로 평가 |
| 임베딩·재작성·판단 모델 | 비교 실험 사이에 고정하고 모델명·프롬프트·설정을 기록 |

Hybrid는 두 검색 분기의 결과를 합치므로 단일 검색 방식과 후보 예산이 같지 않다.
이는 현재 운영 설정의 비교이며, 동일 후보 예산에서의 비교와 구분한다.

KB 확장·청크 변경은 검색 범위 비교와 분리한다. 범위 비교에서는 같은 KB·질문·검색어를 사용하며
실험 중 색인과 정답 라벨을 변경하지 않는다. 전체 KB 라벨은 별도 파일로 확장했고 기존 정답 파일과 KB는 유지한다.
KB에 근거가 있지만 전시실 필터 밖에만 있는 질문을 근거 없음으로 분류하지 않는다.

## 2. 테스트셋과 질문 유형

**전시품 13개 × 질문 유형 6개 × 유형별 4문항 = 총 312문항**이다.
전시품당 24문항이며 각 유형은 전체 52문항이다.

질문마다 주 유형 하나만 부여한다. 보조 태그나 T6 하위 유형을 추가하지 않는다.
여러 성격이 겹치면 해당 질문에서 주로 확인하려는 능력을 기준으로 분류한다.

| 유형 | 평가 목적 | 질문 작성 기준 | 문항 수 |
| --- | --- | --- | ---: |
| T1. 명시적 사실 검색 | 직접적인 사실의 근거 검색 | 문서에 명시된 인물·연대·형태·재료·용도 등을 질문 | 52 |
| T2. 어휘가 다른 질문의 의미 검색 | 표현 차이를 넘어 같은 사실 검색 | 문서 용어와 다른 일상 표현·동의 표현을 사용하되 정보 요구는 명확하게 유지 | 52 |
| T3. 설명에 필요한 근거 검색 | 원리·이유·과정의 근거 확보 | 설명에 필요한 사실을 명시하고 해당 근거가 검색되는지 평가 | 52 |
| T4. 복수 근거 검색 및 비교 | 여러 필수 근거의 동시 확보 | 단일 청크만으로는 요구 사실을 모두 충족할 수 없는 질문이나 비교 질문 | 52 |
| T5. 문맥 의존적 질문 검색 | 생략·대명사·후속 질문 해석 | 고정 history가 있어야 질문의 대상·의도를 해석할 수 있도록 구성 | 52 |
| T6. 근거가 없는 질문의 처리 | 유용한 대안 배경의 검색 | 원질문의 직접 근거는 없지만 유용한 배경이 있을 수 있는 질문 | 52 |
| 합계 | | | **312** |

T1~T5는 고정된 문맥으로 해석한 질문의 **모든 필수 사실을 KB에서 입증할 수 있어야 한다.**
직접 근거를 가진 260문항에 네 가지 주 지표를 적용하되, 선택한 검색 범위의 라벨이 완비된 문항만 채점한다.
설명 과정이 길더라도 한 청크에 충분한 근거가 있으면 T3로 분류할 수 있으며,
T4는 실제로 둘 이상의 청크가 필요해야 한다. 같은 부모 문서의 여러 청크도 복수 근거가 될 수 있다.

T6에는 라벨 2가 없어야 한다. 질문에 도움이 되는 대안 배경은 라벨 1, 도움이 되지 않는 청크는 0이다.
“제작자가 알려져 있지 않다”는 사실이 문서에 명시된 경우에는 직접 근거가 있으므로 T6가 아니다.
대상 자체가 모호해 명확화가 필요한 질문도 T6로 간주하지 않는다.

동일 사실을 묻는 표현 변형은 T2 비교에 활용할 수 있으나, 312문항을 서로 독립적인 312개 정보 요구로 해석하지 않는다.
정답 근거를 공유하는 질문군을 기록하고, 개발용·최종 확인용으로 나눌 경우 같은 질문군을 함께 분리한다.

## 3. 관련성 라벨과 정답 근거

### 관련성 라벨

**질문–청크 쌍마다 0·1·2 중 하나만 부여한다.** 같은 청크도 질문이 달라지면 관련성이 달라질 수 있다.
현재 질문과 고정 문맥을 기준으로 판정하며, 부모 문서 전체의 관련성을 그 문서의 모든 청크에 일괄 적용하지 않는다.

| 라벨 | 정의 | 판정 기준 |
| --- | --- | --- |
| 0: Irrelevant | 무관하거나 실질적인 도움이 없음 | 질문의 답변·이해에 기여하지 않음 |
| 1: Partially Relevant | 유용한 보완 배경 | 질문의 필수 사실을 직접 입증하지는 않지만 이해·대안 설명에 실질적인 도움을 줌 |
| 2: Direct Evidence | 직접 근거 | 질문이 요구하는 필수 사실 중 하나 이상을 직접 입증 |

한 청크가 전체 질문에 답할 수 없어도 필수 하위 사실을 직접 입증하면 2다.
같은 시대나 작품을 언급한다는 이유만으로 1을 부여하지 않는다.
일반 제작법을 특정 유물의 실제 제작 기록으로 확대하거나 추정 표현을 확정 사실로 바꾸지 않는다.

T6의 대안 배경도 원질문의 직접 근거로 격상하지 않는다.
예를 들어 개별 유물의 정확한 소성 온도가 없을 때 일반 제작 과정은 유용한 배경인 1일 수 있지만,
그 유물의 실제 소성 온도를 입증하는 2가 되지는 않는다.

미검토 청크와 판정된 0은 구분한다. 검토 여부는 관리 정보이며 새로운 관련성 등급이 아니다.
선택한 검색 범위에 미판정 청크가 있으면 해당 문항의 검색 결과는 보존하고 품질 지표는 미측정 처리한다.
반환 목록에 우연히 판정된 청크만 있더라도 전체 Recall 분모·이상적 DCG·대체 근거의 완전성을 알 수 없으므로 채점하지 않는다.
정답 라벨을 보완한 뒤 동일 기준으로 비교해야 한다.

### 필수 근거 조합

관련성 등급 외에 **필수 사실별 충분한 청크 조합**을 정의한다.
이는 추가 라벨 체계가 아니라 All-Evidence 계산에 필요한 관계 정보다.

```text
필수 사실 A: [a1] OR [a2]
필수 사실 B: [b1 AND b2] OR [b3]

질문의 충분한 근거: 사실 A AND 사실 B
```

상위 10청크에 a1과 b3이 있으면 성공이다. a1만 있으면 실패다.
모든 라벨 2 청크를 회수하도록 요구하지 않으며, 허용된 대체 경로 하나를 완성하면 해당 사실을 충족한다.
단일 사실 질문에도 근거 그룹을 정의한다. T6는 원질문의 직접 근거가 없으므로 필수 근거 조합을 비워 둔다.

각 허용 경로의 청크들은 합쳐서 해당 사실을 입증해야 한다.
한 청크가 여러 사실을 충족할 수 있으며, 같은 사실을 제공하는 겹친 청크는 대체 경로로 검토한다.
라벨 2와 필수 근거 조합 사이의 누락·불일치를 확인한다.

### 질문별 정답 기록

| 항목 | 기록할 내용 |
| --- | --- |
| 질문 식별 | 질문 ID, 전시품 ID, 주 유형, 전시관·전시실 |
| 입력 | 원질문, 고정 작품 문맥, 고정 history |
| 관련성 | 청크 ID별 단일 관련성 등급 0·1·2 및 판정 이유 |
| 필수 사실 | 질문에 답하기 위해 필요한 사실과 청크의 AND/OR 조합 |
| 근거 출처 | 청크 ID, 부모 문서 ID, 청크 본문 SHA-256, 실제 인용문 |
| T6 판정 이유 | 직접 근거가 없는 요구, 유용한 대안 배경의 범위 및 그 근거 |
| 버전 | 평가셋·KB·청크·정답 라벨의 버전과 해시 |

정답 라벨·필수 사실·근거 인용·T6 판정 이유는 채점에만 사용하며 검색·재작성 모델 입력으로 제공하지 않는다.

### 작성된 데이터 파일

두 파일 모두 스키마는 `gta-retrieval-cases-v2`다. CLI 기본값은 기존 파일로 유지하므로,
범위 비교에는 새 corpus 파일을 명시한다.

| 파일 | 라벨 범위 | 용도 |
| --- | --- | --- |
| [scenrio_cases_v2.json](data/scenrio_cases_v2.json) | 질문별 전시실 안의 모든 청크 | 이전 전시실 평가 재현; corpus 점수는 미측정 |
| [scenario_cases_v2_corpus.json](data/scenario_cases_v2_corpus.json) | 질문별 전체 KB 460청크 | room/corpus를 같은 정답 집합으로 비교 |

제출한 `scenario_cases.json`과 최초 65문항 실험의 보고서·결과는 보존한다.

| 필드 | 내용 |
| --- | --- |
| `references` | 청크 ID별 부모 문서·본문 해시·제목·전시실 등 실제 KB 메타데이터 |
| `cases[].type` | T1~T6 중 하나 |
| `cases[].history` | T5의 고정 `role`·`content` 목록. 나머지 유형은 빈 배열 |
| `cases[].qrels` | 선언한 판정 범위의 모든 청크에 대한 0~2 관련성 판정 |
| `cases[].gold_groups` | 필수 사실과 정답 청크 ID의 AND/OR 조합. T6는 빈 배열 |
| `cases[].evidence_annotations` | 라벨 1·2 청크의 실제 인용문과 판정 이유 |
| `cases[].minimum_required_chunks` | 모든 필수 사실을 충족하는 최소 청크 수. T4는 2 이상, T6는 0 |
| `cases[].unanswerable_reason`, `alternative_scope` | T6의 직접 근거 부재 사유와 대안 배경 범위. 다른 유형은 null |

라벨 범위와 실행 범위는 구분한다. 기존 `judgment_policy.qrels_scope=all_chunks_in_case_gallery_and_room`은
전시실 청크를 모두 판정했다는 뜻이며, 로더가 메모리의 case에 `judgment_scope=room`을 부여한다.
실험 범위는 CLI와 결과 manifest의 `search_scope`로 결정한다. 기존 데이터의
`input_policy.search_scope=gallery_and_room`은 작성 당시 기준으로 보존한다.
새 corpus 파일은 `judgment_policy.qrels_scope=all_chunks_in_corpus`, `input_policy.search_scope=configurable`을 사용한다.
room/corpus 양쪽에서 같은 전체 정답 집합으로 채점한다. Recall 분모와 nDCG 이상적 순위는 room 필터에 맞춰
축소하지 않는다. 따라서 새 라벨을 사용한 room 결과도 이전 전시실 라벨의 결과와 직접 증감 비교하지 않는다.

### 전체 KB 라벨 검토 결과 · 2026-11-18

312개 질문·ID·유형·작품 문맥·고정 history는 변경하지 않았다. 전체 KB 본문을 질문 요구와 대조하고
추가 양성 근거와 기존 근거의 판정을 교차 검토했다. 지정된 유물의 사실을 일반 배경으로 추정하지 않고,
출처의 불확실성 표현과 질문이 지정한 사례 범위를 유지했다.

| 항목 | 결과 |
| --- | ---: |
| 전체 질문–청크 판정 | 143,520쌍 (312 × 460) |
| 기존 판정 | 29,472쌍 |
| 추가 판정 | 114,048쌍 |
| 추가 판정 중 직접 근거 / 배경 근거 | 16쌍 / 31쌍 |
| 기존 범위 안의 등급 보정 | 81쌍 |
| 최종 등급 0 / 1 / 2 | 142,664 / 423 / 433쌍 |
| 실제 인용문·판정 이유가 연결된 양성 판정 | 856건 |
| 근거 그룹이 보완된 문항 | 31개 |

대표적인 보완은 다음과 같다.

| 사례 | 보완 내용 |
| --- | --- |
| S02-T2-04 | 다른 전시실의 「신라토기」가 굽다리접시 부장 용도를 직접 입증하는 대체 근거임을 반영 |
| S03-T3-01·T3-03·T5-03 | 신라 전시실의 「자연유」를 같은 사실의 대체 청크로 반영 |
| S04-T3-04·T5-04 | 투각과 음각의 요구 사실을 나누고 「맞새김무늬」·「오목새김」의 직접 근거 반영 |
| S05-T3-03·S06-T3-03 | 다른 전시실 사리장엄 설명의 향 공양·냄새 제거·마음 정화 근거 반영 |
| S08-T3-03·T3-04 | 금박 외관과 금속 주입 등 하위 사실을 분리하여 「금도금」·「밀랍」의 지원 범위 반영 |
| S09 입적 장소 질문 | 장소가 명확하지 않은 설화 서술은 배경 1로 두고, 명시적인 장소 기록을 직접 근거로 유지 |

T4 52문항 모두 전체 KB의 대체 경로를 고려해도 최소 2개 이상의 청크가 필요하며,
T6 52문항 모두 직접 근거 2는 없고 배경 1은 있다. 질문 유형 교체는 필요하지 않았다.
같은 본문이 서로 다른 청크 ID로 존재하면 각각 판정하고 충분한 대체 경로를 OR로 연결했다.
이 경우 Recall 분모는 늘 수 있지만 All-Evidence는 대체 경로 하나로도 충족할 수 있다.

양쪽 검색 범위의 로컬 검증에서 `complete_cases=312`, `incomplete_cases=0`, `metrics_ready=true`를 확인했다.
이는 실제 검색 실행 결과가 아니며, 독립 전문가 검토 완료를 의미하지 않는다.
새 유효 근거를 발견하면 라벨 버전을 갱신한다.

추가 재검수에서 배경 근거 누락 2건과 직접 근거 대안 1건을 보완했다.
현재 버전은 `chunk-retrieval-312-corpus-20261118-r2`이며,
[재검수 범위와 변경 내역](docs/corpus-label-recheck-2026-11-18.md)에 상세 내용을 기록했다.
이번 추가 검토는 후보 선별을 통한 재검수이며 모든 질문–청크 쌍의 독립 전수 검수를 의미하지 않는다.

새 데이터는 파일 해시가 달라 기존 query-source를 그대로 재사용할 수 없다.
아래 실행 예시처럼 새 데이터셋으로 검색어 준비부터 실행한다. 결과 파일과 기존 보고서는 덮어쓰지 않는다.

## 4. 평가 지표

### T1~T5의 주 지표

검색 범위의 라벨이 완비되고 모든 질문이 정상 완료하면 평가 대상은 **260문항**이다.
각 질문에서 점수를 계산하고 질문별 산술 평균을 보고한다.

| 지표 | 질문별 계산 기준 |
| --- | --- |
| Recall@5 | 상위 5청크의 라벨 2 청크 수 ÷ 해당 질문의 전체 라벨 2 정답 청크 수 |
| MRR@10 | 상위 10청크에서 첫 라벨 2 청크 순위의 역수. 없으면 0으로 두고 전체 질문에서 평균 |
| nDCG@10 | 라벨 0·1·2의 이득을 0·1·3으로 두고 순위 할인한 DCG를 이상적 DCG로 나눔 |
| All-Evidence Hit@10 | 상위 10청크가 모든 필수 사실의 허용 근거 조합을 충족하면 1, 아니면 0 |

nDCG의 이득은 `2^label - 1`, 순위 할인은 `log2(rank + 1)`을 사용한다.
이상적 순위는 해당 질문의 확정된 전체 청크 라벨을 내림차순으로 정렬한 상위 10개다.

Recall의 분모에는 대체 가능한 라벨 2 청크도 각각 포함된다.
따라서 Recall이 1 미만이어도 충분한 대체 근거를 확보하면 All-Evidence는 성공할 수 있다.
T1~T5에서 라벨 2나 필수 근거 조합이 없는 질문은 점수를 매기기 전에 데이터 오류로 처리한다.

All-Evidence는 라벨 2 청크 하나의 존재나 부모 문서의 도달 여부로 대체하지 않는다.
실제로 반환된 청크의 ID·부모 ID·본문 해시를 정답과 대조하며,
반환되지 않은 같은 부모의 다른 청크를 추가해 근거를 충족시키지 않는다.

### T6의 별도 평가

T6는 52문항이며 T1~T5의 주 지표 평균에 섞지 않는다.
아래 T6 판정 역시 검색 범위의 라벨이 완비된 경우에 적용한다.

- **라벨 1이 있는 질문:** 같은 nDCG@10 공식으로 유용한 배경의 순위를 평가하고 T6 결과로 별도 집계한다.
- **라벨 1도 없는 질문:** 이상적 DCG가 0이므로 nDCG는 N/A로 두고 해당 문항 수를 표시한다.
- T6의 Recall@5·MRR@10·All-Evidence Hit@10은 N/A다. 임의의 0점이나 1점을 넣지 않는다.
- 유용한 배경을 검색해도 원질문의 직접 근거를 확보한 것으로 간주하지 않는다.
- 별도의 대안 근거 Hit 지표나 T6 하위 분류를 추가하지 않는다.

T6 nDCG는 **대안 설명에 활용할 배경을 찾았는지**를 측정한다.
대안 설명의 작성 품질이나 근거 채택·거절 능력을 측정하지 않는다.
항상 top-k를 반환하는 검색기에서 결과가 비어 있지 않다는 사실만으로 실패로 판단하지 않는다.

### 집계와 실패 처리

검색 범위의 라벨이 부족하면 해당 문항의 네 주 지표·T6 nDCG·최종 근거 충족 진단을 모두 null로 두고
`incomplete_judgments`를 기록한다. 기존 전시실 파일을 corpus에서 실행하면 312문항 모두 해당하며 각 품질 지표의 `n=0`이다.
새 corpus 파일은 두 범위 모두 라벨이 완비되어 있어 정상 완료 시 주 지표 `n=260`, T6 nDCG `n=52`다.
이는 검색 실행 오류가 아니므로 결과·순위·시간은 저장하고 다음 실행을 계속한다.
존재하지 않는 청크·본문 변조·room 모드의 범위 밖 결과는 라벨 부족으로 숨기지 않고 여전히 거절한다.

전체 평균과 유형별·전시품별 결과를 함께 보고한다.
특히 **T4의 52문항에 대한 All-Evidence Hit@10**을 별도로 제시한다.

정상 완료했지만 검색 결과가 비어 있으면 T1~T5의 네 지표는 0이다.
라벨 1이 있는 T6에서 빈 결과는 nDCG 0이다.
오류·시간 초과·취소·누락은 정상적인 빈 검색과 구분하고 품질 평균에서 제외하되,
예정 문항 수·정상 완료 수·실패 수·지표별 실제 표본 수를 반드시 함께 표시한다.
비교 집합이 달라졌다면 같은 질문에서의 비교 결과도 별도로 제시한다.

## 5. 고정 문맥과 질의 재작성 비교

### T5의 고정 history

T5는 사전에 작성·검토한 history와 작품 문맥을 모든 실행에 동일하게 제공한다.
각 질문은 저장된 문맥에서 시작하며 앞선 평가 질문의 실행 결과를 이어받지 않는다.
T1~T4와 T6는 빈 history와 고정 작품 문맥으로 실행한다.

대명사·생략된 대상을 해석할 정보는 포함하되, 현재 질문에서 새로 찾아야 할 답을 미리 넣지 않는다.
실행 중 초기 해설이나 선행 답변을 생성하지 않는다. 질문과 history를 합쳐 해석해도 모호하면 질문을 수정한다.

### 비교 실험의 통제 조건

| 비교 목적 | 고정하는 것 | 변경하는 것 |
| --- | --- | --- |
| 검색 방식 비교 | 원질문·문맥·실제 검색어·KB·검색 범위·각 방식의 후보 설정·최종 K | Dense / BM25 / Hybrid |
| 검색 범위 비교 | 원질문·문맥·실제 검색어·KB·검색 방식·후보 설정·최종 K | room / corpus |
| 재작성 효과 비교 | 원질문·문맥·검색 방식·KB·검색 범위·후보 설정·최종 K | 재작성 off / always / conditional |
| 재정렬 효과 비교 | 검색어·검색 후보 목록·KB·질문·정답 라벨 | 재정렬 적용 여부와 설정 |

재작성 질의로 검색 방식·범위를 비교할 때는 **질문별 판단·재작성 결과를 한 번 확정해 저장하고 모든 조합에 공통으로 사용한다.**
각 검색 방식 실행마다 재작성 모델을 다시 호출하면 검색어가 달라질 수 있으므로 검색기만의 비교로 해석하지 않는다.

재작성 효과 비교에서는 off일 때 원질문을 사용하고, always/conditional은 동일한 원질문·고정 문맥을 입력받는다.
고정 history를 재작성에 사용했는지, 실제 검색기에 어떤 문자열이 전달됐는지를 기록한다.
T5에서 재작성 off의 결과는 문맥을 해석해 질의를 보완한 경우와 비교하는 기준선이며,
이 결과만으로 대화 문맥을 이해하는 검색기의 성능을 주장하지 않는다.

검색은 항상 수행한다. 재작성 조건부 판단과 검색 생략 정책을 섞지 않는다.
모델·프롬프트·후보 예산 등 다른 조건도 동시에 변경하지 않는다.
공통 질의를 재사용한 검색 지연과 실제 판단·재작성까지 포함한 처리 지연을 구분해 기록한다.
반복 횟수와 각 실행을 남기고, 단일 실행의 작은 차이를 안정적인 우위로 단정하지 않는다.

## 6. 질문 작성과 의미적 검증

전시품 하나의 24문항을 먼저 작성·검토해 기준을 점검한 뒤 나머지 전시품으로 확장한다.
자료가 부족한 유형을 채우기 위해 근거 없는 설명이나 불필요한 필수 문서를 만들지 않는다.

1. **사실과 질문을 정렬한다.** 실제 KB에서 확인 가능한 사실을 목록화하고 질문이 요구하는 최소 사실을 확정한다.
   질문에 이미 주어진 전제나 묻지 않은 세부 사항을 필수 근거로 추가하지 않는다.
2. **대체 근거를 찾는다.** 기존 정답 후보와 여러 검색 방식의 결과뿐 아니라 같은 전시실의 다른 청크도 검토한다.
   T6는 전체 KB도 확인해 근거 부재와 검색 범위 제약을 구분한다.
3. **라벨을 판정한다.** 인용문이 질문의 필수 사실을 직접 입증하는지, 유용한 배경인지, 무관한지를 구분한다.
   일반 지식과 특정 유물의 이력, 추정과 확정을 혼동하지 않는다.
4. **근거 조합을 검토한다.** 각 허용 경로로 필요한 사실을 모두 입증할 수 있는지 확인한다.
   충분한 대체 청크의 누락과 과도한 AND 조건을 점검한다. T4는 실제 최소 근거 청크 수가 2개 이상인지 확인한다.
5. **출처를 대조한다.** 청크·부모 ID, 본문 해시, 인용문 포함 여부, 검색 범위를 검증한다.
   출처 일치만으로 의미적 정답성이 검증됐다고 보고하지 않는다.
6. **라벨을 고정한다.** 가능하면 작성자와 다른 검토자가 검색 방식·점수를 보지 않고 검토하고,
   불일치를 해결한 뒤 평가셋과 라벨 버전을 확정한다.

추가 유효 근거를 발견하면 모든 검색 방식에 공통으로 적용할 라벨을 갱신하고 같은 기준으로 재평가한다.
성능을 높이기 위해 질문이나 정답을 특정 검색 결과에 맞추지 않는다.

## 7. 실험 기록과 결과 보고

### 실행별 기록

- 평가셋·정답 라벨·KB·청크·색인·프롬프트 버전과 해시, 실행 ID·시각·반복 번호.
- 모델, 검색 방식·범위, 후보 수, 결합 설정, 재정렬 여부, 최종 K, 재작성 정책.
- `manifest.search_scope`·`settings.search_scope` 및 문항별 `search_scope`, 라벨 범위와 판정 누락 수.
- 원질문, 고정 작품 문맥·history, 재작성 여부·결과, 실제 검색어, 공통 질의 재사용 여부.
- 원래 후보 목록과 중복 제거한 평가 순위, 청크 ID·부모 ID·본문·점수, 최종 5개 목록.
- 실행 상태·단계별 시간, 지표별 점수·표본 수·N/A 및 제외 사유.

정답 정보는 검색 입력과 분리해 채점 시에만 결합한다.
답변 생성은 비활성화하고 답변 및 첫 답변 토큰 지연은 미측정으로 기록한다.
기존 결과를 덮어쓰지 않고 원시 검색 결과와 집계 결과를 함께 보관한다.

### 보고할 결과

| 구분 | 보고 내용 |
| --- | --- |
| 실행 현황 | 전체 예정 312개, 완료·오류·시간 초과·취소·누락 수 |
| 채점 가능 여부 | 검색 범위의 판정 완비 여부·라벨 부족으로 미측정인 문항 수. 검색 실패와 구분 |
| T1~T5 전체 | 네 지표 평균, 예정 260개와 실제 지표별 표본 수 |
| 유형별 | T1~T5 각각 예정 52개, 네 지표와 실제 표본 수 |
| 복수 근거 | T4 All-Evidence Hit@10 및 실패한 필수 사실·근거 조합 |
| T6 | 라벨 1이 있는 질문의 nDCG@10, 평가 대상 수·실제 채점 수·N/A·실패 수 |
| 전시품별 | 유형 구성 및 지표별 결과 |
| 해석 조건 | 공통 질문 집합, 반복 변동, 공유 근거·표현 변형, 후보 예산 차이 |

T6의 N/A 수와 실행 실패 수를 혼합하지 않는다.
진행률 100%는 모든 질문을 처리했다는 뜻이며, 검색 품질 합격이나 모든 실행의 성공을 뜻하지 않는다.

## 8. 실행 방법

### 준비와 옵션

아래 명령은 모두 **저장소 루트**에서 실행한다. 기본 데이터는 `data/scenrio_cases_v2.json`이며,
기본 KB는 `data/artifacts/knowledge-index/chunks.jsonl`이다. `--cases`와 `--chunks`로 경로를 지정할 수 있다.
`validate`와 `score`는 API 설정·네트워크 없이 실행한다. `run`에는 Qdrant와 선택한 모델의 API 설정이 필요하다.

Core 환경과 `apps/core/.env`를 준비하고 Qdrant를 실행한다. 호스트에서 실행할 때는 컨테이너 이름 대신
공개 주소를 사용한다. 아래 예시는 `http://127.0.0.1:6333`이며 실제 서버·포트에 맞게 변경한다.
출력 부모 디렉터리는 미리 존재해야 하고, 매번 새 출력 파일명을 사용한다. 기존 파일은 덮어쓰지 않는다.

| 옵션 | 사용법 |
| --- | --- |
| `--mode retrieval` | 원질문 또는 저장된 검색어로 검색. `always/off`만 허용하며 판단·재작성 호출 없음 |
| `--mode dialogue` | 고정 작품 문맥·history로 판단·재작성을 적용한 뒤 검색. 답변·선행 해설 생성 없음 |
| `--retrieval-mode` | `dense`, `bm25`, `hybrid`; 기본값 `dense` |
| `--search-scope` | `room`, `corpus`; run·validate 기본값은 `room`이며 `RAG_SEARCH_SCOPE`보다 우선 |
| `--retrieval-policy` | 새 평가에서는 `always`만 허용 |
| `--rewrite-mode` | `off`, `always`, `conditional`; 기본값 `off` |
| `--queries-from` | 동일 데이터셋·KB로 실행한 원시 JSONL의 실제 검색어를 재사용. `retrieval/always/off`에서만 허용 |
| `--case-id` | 질문 ID 선택. 여러 번 지정 가능 |
| `--question-type` | T1~T6 중 선택. 여러 번 지정 가능하며 `--case-id`와 함께 쓰면 교집합 |
| `--turn-timeout` | 질문 전체 제한 시간(초), 기본 120 |
| `--repeat-index` | manifest에 기록할 양의 반복 번호, 기본 1. 실행을 자동 반복하지는 않음 |
| `--no-progress` | stderr의 tqdm 진행 표시 비활성화 |

검색 방식·범위·정책·재작성 정책은 CLI 값이 적용되므로 `.env` 값에만 의존하지 않는다.
후보 수·최종 K·RRF·모델·개별 API 제한 시간은 `RAG_*` 설정을 사용하고 manifest에 기록한다.
현재 운영 검색 조립은 재정렬을 지원하지 않으므로 `RAG_RERANK_ENABLED=false`로 실행한다.
재정렬을 켠 실험은 해당 기능 구현 후 별도 비교한다.

- Dense·Hybrid: `RAG_EMBEDDING_API_KEY` 필요.
- 재작성 `always`·`conditional`: `RAG_LLM_API_KEY` 필요. 사용 모델은 `RAG_REWRITE_MODEL`이다.
- 재작성 `conditional`: `RAG_DECISION_API_KEY`도 필요.
- BM25 원질문 검색 또는 검색어 재사용: 임베딩·재작성·판단 모델 키가 필요하지 않다.
- 재사용 실행은 `RAG_REWRITE_MODEL`을 다시 호출하지 않는다. source의 재작성 정보와 이번 실행 설정을 구분해 기록한다.

### 8.1. 전시실·전체 KB 실험 셸

두 셸은 재검수한 `scenario_cases_v2_corpus.json`을 기본 데이터로 사용한다.
이는 Python CLI 자체의 기본값인 기존 전시실 파일과 다르며, `--cases`로 변경할 수 있다.
준비된 Core 가상환경과 `apps/core/.env`를 사용해 다음 순서로 실행한다.

1. 로컬 시나리오·KB 검증.
2. 해당 검색 범위의 조건부 재작성과 Dense 검색으로 검색어를 한 번 준비. `--queries-from`을 지정하면 생략.
3. 저장된 동일 검색어로 해당 범위의 Dense·BM25·Hybrid를 순차 실행.

```bash
# 전시실 제한 검색
bash apps/core/src/glance_core/rag/evaluation/validate.sh

# 전체 KB 검색
bash apps/core/src/glance_core/rag/evaluation/validate_kb.sh
```

**기본 실행은 외부 API·Qdrant를 호출한다.** 각 셸을 독립 실행하면 검색어 준비 1회 + 비교 3회다.
두 셸에서 각각 재작성하면 검색어가 달라질 수 있다. **범위의 영향만 비교하려면 room에서 만든 검색어를 corpus에서 재사용한다.**
예를 들어 아직 존재하지 않는 출력 디렉터리 이름을 지정해 다음처럼 실행한다.

```bash
bash apps/core/src/glance_core/rag/evaluation/validate.sh \
  --output-dir data/artifacts/knowledge-index/room-corpus-comparison-room-r1

bash apps/core/src/glance_core/rag/evaluation/validate_kb.sh \
  --queries-from data/artifacts/knowledge-index/room-corpus-comparison-room-r1/query-source.jsonl \
  --output-dir data/artifacts/knowledge-index/room-corpus-comparison-corpus-r1
```

이 비교 순서는 준비 1회 + room 3회 + corpus 3회로 총 7회다.
`--output-dir`를 생략하면 실행마다 `data/artifacts/knowledge-index/evaluation-날짜시각-고유값/`을 만든다.
시각은 한국 시간이다. 검색어 준비를 수행한 디렉터리에 `query-source.jsonl`과 그 summary가 생기며,
각 셸의 디렉터리에는 해당 범위의 결과만 저장된다.

```text
room-dense.jsonl     room-dense-summary.json
room-bm25.jsonl      room-bm25-summary.json
room-hybrid.jsonl    room-hybrid-summary.json
corpus-dense.jsonl   corpus-dense-summary.json
corpus-bm25.jsonl    corpus-bm25-summary.json
corpus-hybrid.jsonl  corpus-hybrid-summary.json
```

기존 전시실 파일로 실행한 corpus summary는 N/A다. 새 corpus 파일을 사용하면 두 범위 모두 같은 라벨로 채점한다.

[validate.sh](validate.sh)와 [validate_kb.sh](validate_kb.sh)는 실행 위치와 관계없이 저장소 루트를 찾아 이동한다.
KB 전용 셸은 공통 실행 절차를 재사용하며 범위를 corpus로 고정한다.
상대 경로 인자는 저장소 루트 기준이고, 공백이 있는 경로는 따옴표로 감싼다.
Core 가상환경이 없다면 먼저 `uv sync --project apps/core --locked`로 준비한다.
실험 단계는 `uv run --offline --no-sync`로 이미 설치된 환경과 dotenv 설정을 사용하며 의존성을 자동 설치하지 않는다.

| 셸 옵션 | 의미 |
| --- | --- |
| `--validate-only` | 로컬 검증만 실행. API·Qdrant·dotenv·uv 없이 사용 가능하며 결과 디렉터리를 만들지 않음 |
| `--search-scope room` | `validate.sh` 기본값. 전시실에서 세 방식 실행 |
| `--search-scope corpus` 또는 `both` | `validate.sh`의 선택 옵션. 전체 KB만 또는 두 범위 6개 조합을 한 번에 실행. KB 전용 셸에서는 이 옵션을 허용하지 않음 |
| `--rewrite-mode off` | 준비 단계를 생략하고 원질문으로 해당 범위의 세 방식 실행 |
| `--rewrite-mode always` | 공통 검색어 준비 시 항상 재작성. 기본값은 `conditional` |
| `--queries-from FILE` | 기존 원시 JSONL을 공통 검색어로 사용. 준비 단계를 생략하고 세 방식 실행; 이 옵션이 재작성 모드보다 우선 |
| `--env-file FILE` | 기본 `apps/core/.env` 대신 사용할 설정 파일 |
| `--qdrant-url URL` | 사용할 서버 주소. 기본은 환경변수 `RAG_QDRANT_URL`, 없으면 `http://127.0.0.1:6333` |
| `--output-dir DIR` | 새 결과 디렉터리 지정. 이미 존재하면 종료하며 기존 결과를 덮어쓰지 않음 |
| `--cases`, `--chunks` | 검증과 모든 실험에 공통 적용. 두 셸의 기본 cases는 `scenario_cases_v2_corpus.json` |
| `--case-id`, `--question-type` | 모든 실험에 동일하게 적용할 문항 선택. 데이터 검증 자체는 전체 파일 대상 |
| `--turn-timeout`, `--repeat-index`, `--no-progress` | 모든 실험에 전달할 실행 옵션 |

예를 들어 한 문항으로 연결을 확인하거나 원질문 기준선을 실행할 수 있다.

```bash
bash apps/core/src/glance_core/rag/evaluation/validate.sh --case-id S01-T5-01
bash apps/core/src/glance_core/rag/evaluation/validate.sh --rewrite-mode off
bash apps/core/src/glance_core/rag/evaluation/validate_kb.sh --rewrite-mode off
```

검증·검색어 준비·비교 중 실행 오류가 발생하면 다음 단계를 실행하지 않는다.
라벨 부족 경고는 실행 오류가 아니며 corpus의 결과 저장과 후속 조합 실행을 막지 않는다.
이미 저장된 결과는 남기며, 실패한 실행을 새 파일로 다시 수행하거나 성공한 source를 `--queries-from`으로 재사용한다.
셸은 Qdrant를 자동 기동하지 않는다. `.env`의 다른 설정은 사용하되 재정렬은 끔으로 고정한다.

**로컬 데이터 검증만 필요한 경우** 다음 중 하나를 실행한다.

```bash
bash apps/core/src/glance_core/rag/evaluation/validate.sh --validate-only
bash apps/core/src/glance_core/rag/evaluation/validate_kb.sh --validate-only
uv run --project apps/core --locked python -m glance_core.rag.evaluation validate \
  --cases apps/core/src/glance_core/rag/evaluation/data/scenario_cases_v2_corpus.json --search-scope room
uv run --project apps/core --locked python -m glance_core.rag.evaluation validate \
  --cases apps/core/src/glance_core/rag/evaluation/data/scenario_cases_v2_corpus.json --search-scope corpus
```

정상 결과는 312문항·460청크, T1~T6 각각 52개다. 선언한 판정 범위의 모든 qrels, T4 최소 근거 수,
T5 history, T6 조건, 청크·원문 해시와 실제 인용문을 검사한다.
추가로 `label_coverage`에 선택 범위의 라벨 완비 여부를 출력한다. 새 corpus 파일은 두 범위 모두
`complete_cases=312`, `incomplete_cases=0`, `metrics_ready=true`다. 기존 전시실 파일의 corpus 검증은
`incomplete_cases=312`, `metrics_ready=false`다. 각 셸은 자신이 실행할 검색 범위의 라벨을 검증한다.
이 검사는 저장한 라벨의 구조·출처 정합성 검사이며 추가 대체 근거의 의미적 검토를 대신하지 않는다.

### 8.2. 원질문 기준선

```bash
uv run --project apps/core --locked --env-file apps/core/.env \
  env RAG_QDRANT_URL=http://127.0.0.1:6333 RAG_RERANK_ENABLED=false \
  python -m glance_core.rag.evaluation run \
  --cases apps/core/src/glance_core/rag/evaluation/data/scenario_cases_v2_corpus.json \
  --mode retrieval --retrieval-mode dense \
  --search-scope room \
  --retrieval-policy always --rewrite-mode off \
  --output data/artifacts/knowledge-index/retrieval-312-dense-raw.jsonl \
  --report data/artifacts/knowledge-index/retrieval-312-dense-raw-summary.json
```

BM25·Hybrid는 `--retrieval-mode`와 두 출력 파일명을 함께 바꾼다. 전체 KB 검색은
`--search-scope corpus`를 지정하고 출력 파일명을 구분한다. 제출한 최초 65문항 스키마에는 corpus를 허용하지 않는다.
T5의 고정 history는 기록하지만 원질문 검색에서는 검색어에 합치거나 모델로 해석하지 않는다.
이 기준선과 재작성 실행을 비교해 문맥을 반영한 질의 보완의 효과를 확인한다.

### 8.3. 고정 문맥을 사용하는 재작성 실험

다음 실행은 모든 질문에서 검색하고, 필요 여부를 판단해 재작성한다.
T5는 데이터의 history를 사용하고 다른 유형은 빈 history를 사용한다.

```bash
uv run --project apps/core --locked --env-file apps/core/.env \
  env RAG_QDRANT_URL=http://127.0.0.1:6333 RAG_RERANK_ENABLED=false \
  python -m glance_core.rag.evaluation run \
  --cases apps/core/src/glance_core/rag/evaluation/data/scenario_cases_v2_corpus.json \
  --mode dialogue --retrieval-mode dense \
  --search-scope room \
  --retrieval-policy always --rewrite-mode conditional \
  --output data/artifacts/knowledge-index/retrieval-312-query-source.jsonl \
  --report data/artifacts/knowledge-index/retrieval-312-query-source-summary.json
```

`--rewrite-mode always`는 판단 없이 항상 재작성하고, `off`는 판단·재작성을 생략한다.
정책을 바꿀 때는 출력 파일명도 바꾼다. 이 결과는 재작성과 Dense 검색을 포함한 실행이며,
원시 JSONL을 다음의 공통 검색어 비교에도 사용할 수 있다.

처음에는 `--case-id S01-T5-01`과 별도의 출력 이름으로 한 문항을 확인할 수 있다.
일부 문항만 실행한 파일은 해당 문항의 재사용에만 쓸 수 있으며 전체 312문항의 검색어를 대신하지 않는다.

### 8.4. 동일 검색어로 검색 범위 × 검색 방식 비교

위에서 저장한 **동일한 원시 JSONL**을 6개 조합 모두에 지정한다. summary JSON이 아니다.
비교 실행에서는 재작성·판단을 다시 호출하지 않고 저장된 `retrieval_query`를 그대로 검색한다.
검색 범위는 재작성 입력 문맥에 포함하지 않으므로 동일 데이터·질문·history라면 범위를 달리해 재사용할 수 있다.

```bash
for scope in room corpus; do
  for mode in dense bm25 hybrid; do
    uv run --project apps/core --locked --env-file apps/core/.env \
      env RAG_QDRANT_URL=http://127.0.0.1:6333 RAG_RERANK_ENABLED=false \
      python -m glance_core.rag.evaluation run \
      --cases apps/core/src/glance_core/rag/evaluation/data/scenario_cases_v2_corpus.json \
      --mode retrieval --retrieval-mode "$mode" --search-scope "$scope" \
      --retrieval-policy always --rewrite-mode off \
      --queries-from data/artifacts/knowledge-index/retrieval-312-query-source.jsonl \
      --output "data/artifacts/knowledge-index/retrieval-312-${scope}-${mode}-replay.jsonl" \
      --report "data/artifacts/knowledge-index/retrieval-312-${scope}-${mode}-replay-summary.json"
  done
done
```

재사용 전에 데이터셋·KB 해시, 원질문·작품 문맥·history, 실행 ID와 중복을 검사한다.
선택한 문항의 source 기록이 누락·실패했거나 실제 검색어가 없으면 외부 연결 전에 거절한다.
일부 문항만 성공한 source를 사용할 때는 `--case-id` 또는 `--question-type`으로 성공한 범위를 명시한다.
잘못된 문항을 자동으로 원질문 검색으로 대체하지 않는다.

현재 실행에서는 `original_query`·고정 history를 유지하고, 실제 검색어와 원래 재작성 문자열,
`query_reused=true`, source 파일 해시·run ID·설정을 기록한다.
재사용 실행의 지연에는 source의 판단·재작성 시간이 포함되지 않는다.

### 8.5. 결과 재채점과 확인

```bash
uv run --project apps/core --locked python -m glance_core.rag.evaluation score \
  --cases apps/core/src/glance_core/rag/evaluation/data/scenario_cases_v2_corpus.json \
  --input data/artifacts/knowledge-index/retrieval-312-room-hybrid-replay.jsonl \
  --output data/artifacts/knowledge-index/retrieval-312-room-hybrid-replay-rescored.json
```

재채점은 데이터셋과 원시 기록만 사용하며 외부 서비스를 호출하지 않는다.
검색 범위는 manifest에서 읽으므로 score에 범위 옵션을 다시 전달하지 않는다. 범위 필드가 없는 이전 기록은 room으로 처리한다.
후보·최종 청크의 ID·부모·본문 해시와 검색 범위를 검사한다. 유효한 corpus 미판정 청크는 보존하고,
그 문항의 품질 지표는 미측정으로 둔다. 존재하지 않는 청크·변조·room의 범위 밖 결과는 거절한다.
모든 문항의 결과 행이 있으면 `complete=true`지만, 오류가 없는지는 `status_counts`로 별도 확인한다.

| 결과 위치 | 확인할 내용 |
| --- | --- |
| `summary` | 예정·완료·실패·누락 수와 T1~T5 네 지표. 새 corpus 파일은 두 범위 모두 정상 완료 시 각 `n=260` |
| `summary.search_scope` | 해당 실행의 room/corpus 범위 |
| `summary.judgments_complete` | 선택 검색 범위의 라벨이 모든 예정 문항에서 완비됐는지 |
| `summary.unscored_judgment_cases` | 실행은 완료했지만 라벨 부족으로 채점하지 않은 문항 수. 새 corpus 파일은 0, 기존 전시실 파일의 corpus 실행은 312 |
| `summary.t6_ndcg_at_10` | T6만의 nDCG. 새 corpus 파일은 두 범위 모두 정상 전체 실행 시 `n=52` |
| `summary.t6_no_background_cases` | 배경 정답도 없어 N/A인 T6 수. 실행 실패 수와 별개 |
| `by_question_type.T4.all_evidence_hit_at_10` | 복수 근거 52문항의 성공률 |
| `by_question_type`, `by_scenario` | 유형별·전시품별 결과와 실제 표본 수 |
| 각 지표의 `case_ids` | 해당 평균에 사용한 질문 목록. 실행 간 공통 집합 비교에 사용 |
| `cases[].metrics.evaluation_ranking` | 최초 등장 청크 ID만 남긴 실제 평가 순위 |
| `cases[].metrics.unjudged_returned_chunk_ids` | 실제 반환됐으나 해당 질문의 관련성 판정이 없는 청크 |
| `cases[].metrics.unjudged_scope_chunk_count` | 검색 범위 전체에서 판정이 없는 청크 수 |
| `cases[].metrics.missing_facts_at_10` | 상위 10청크에서 확보하지 못한 필수 사실 |
| `cases[].metrics.missing_facts_final` | 최종 5청크에서 확보하지 못한 필수 사실 |

`run`은 모든 선택 문항이 정상 완료하면 종료 코드 0, 실패가 있으면 2다.
`score`는 결과 행이 모두 있으면 0, 누락이 있으면 2이며 실행 실패 수는 별도로 보고한다.
라벨 부족으로 모든 지표가 null이어도 검색 결과가 정상적으로 저장됐다면 실행 종료 코드는 0이다.
`complete=true`와 `judgments_complete=true`는 다른 의미이므로 둘 다 확인한다.
반복 실험은 같은 설정·질문 집합으로 새 파일명과 `--repeat-index`를 지정해 실행하고 run ID·시각을 함께 보관한다.

## 9. 구현 구성과 로컬 검증

| 파일 | 역할 |
| --- | --- |
| [cases.py](cases.py) | 청크 스키마·KB·판정 범위·고정 문맥 검증. 제출한 최초 스키마 로드도 유지 |
| [metrics.py](metrics.py) | 실제 상위 청크의 네 지표, T6 분리, 라벨 부족과 실행 실패의 구분, 유형·전시품별 집계 |
| [runner.py](runner.py) | 운영 검색 workflow를 통한 room/corpus 실행, 정답 정보 분리, 답변 생성 차단 |
| [queries.py](queries.py) | 저장된 검색어와 원질문·문맥의 정합성 검증 및 재사용 |
| [__main__.py](__main__.py) | validate / run / score, 질문 선택·검색어 재사용·tqdm 진행 표시 |
| [validate.sh](validate.sh), [validate_kb.sh](validate_kb.sh) | 공통 corpus 라벨을 사용한 전시실·전체 KB 검색 방식 비교 |

```bash
uv run --project apps/core --locked python -m unittest discover \
  -s apps/core/src/glance_core/rag/tests -p 'test_evaluation*.py' -v
```

2026-11-18 로컬 검증에서 평가 관련 테스트 100개가 통과했다.
312문항·460청크 검증과 대역 검색기를 사용한 전체 312문항 실행·채점·검색어 재사용도 확인했다.
대역 실행의 네 주 지표 표본 수는 260, T6 nDCG 표본 수는 52였다.
이는 코드 검증이며 실제 검색 품질 측정이 아니다. 외부 API·Qdrant 실험은 실행하지 않았다.
추가로 같은 실제 데이터와 저장된 검색어를 사용한 6개 조합의 대역 실행에서 각 312문항의 완료·보존을 확인했다.
당시 전시실 라벨을 사용한 room은 기존 표본 수를 유지했고 corpus는 라벨 부족 312문항을 검색 실패 없이 미측정 처리했다.

검사는 청크 순위와 부모 문서 순위의 차이, AND/OR 대체 근거, T6 N/A·분리 집계,
빈 검색과 실행 실패, 고정 history 전달, 검색어 재사용 시 재작성 호출 없음 등을 포함한다.
각 셸의 준비·3개 방식 실행, 명시적인 both의 6개 조합, 공통 검색어 전달, 실패 시 중단과 기존 결과 보호는
가짜 uv 명령을 사용해 검사했으며 실제 실험 API는 호출하지 않았다.
검색 범위별 요청 필터·전시실 조회 생략·메타데이터 정합성과 corpus 라벨 부족의 N/A 처리도 로컬 대역으로 확인했다.
새 `scenario_cases_v2_corpus.json`은 별도로 두 범위의 validate와 312문항 대역 채점을 수행했다.
양쪽 모두 라벨 부족 미측정 0개, 네 주 지표 표본 수 260개, T6 nDCG 표본 수 52개를 확인했다.
이는 데이터·채점기 연결 검사이며 검색 품질 점수나 실제 API 실험 결과는 아니다.
최초 65문항의 데이터·보고서·결과는 변경하지 않으며, 새 평가와 직접 증감 비교하지 않는다.

## Cohere 재정렬 전후 비교 (312문항)

[`rerank_suite.py`](rerank_suite.py)는 11월 19일 v1 전시실 기준 실행의 Dense, BM25, Hybrid 후보를 비교한다.
세 방식은 같은 조건부 재작성 결과와 작품·대화 문맥을 사용한다. 각 방식의 기존 상위 20청크(20개 미만이면 전부)를
`rerank-v5.0-fast`에 넘기고, 원래 순서와 반환 순서를 같은 청크 라벨로 채점한다.
T1~T5에는 네 주 지표와 최종 5개 근거 충족률, T6에는 배경 nDCG@10과 배경 Hit@5를 집계한다.

저장소 루트에서 Core의 Python 3.11 환경으로 실행한다. 실행 잠금에는 Python 표준 라이브러리 `fcntl`을 사용한다(Linux/macOS).
입력은 `data/artifacts/knowledge-index/evaluation-20261119-002434-wQ9Aw0/room-{dense,bm25,hybrid}-summary.json` 세 파일과
[`scenario_cases_v2_corpus.json`](data/scenario_cases_v2_corpus.json)이다.

**입력·진행 상황 확인.** 아래 명령은 API 키 없이 입력, 재정렬 전 기준 점수, 기존 완료 파일을 검사하고 남은 건수를 출력한다. Cohere 호출과 결과 쓰기는 수행하지 않는다.

```sh
uv run --project apps/core --locked python -m glance_core.rag.evaluation.rerank_suite --check
```

**실제 평가 시작 또는 재개.** `apps/core/.env`에 `RAG_RERANKER_API_KEY`를 설정한 후, 평가를 시작할 때에만 다음 명령을 실행한다.

```sh
uv run --project apps/core --locked --env-file apps/core/.env python -m glance_core.rag.evaluation.rerank_suite --run
```

호출 시작 간격은 세 방식 전체에서 최소 7초다. 성공할 때마다 `data/artifacts/knowledge-index/rerank-v1-room-312/`에
방식·문항별 순위와 점수를 저장한다. 처음부터 936회를 모두 호출하면 첫 요청부터 마지막 요청을 시작할 때까지 최소 1시간 49분 5초가 걸린다.
이전 Node.js 실행에서 저장한 결과도 같은 입력 지문과 순위로 검증해 재사용한다. 완료 파일이 13개라면 남은 요청은 923건이다.
Ctrl+C로 중단한 뒤 같은 `--run` 명령으로 재개할 수 있다. 응답을 저장하기 전에 중단한 문항은 재개 시 다시 요청한다.
HTTP 오류는 상태 코드와 서버의 재시도 안내를 출력하고 중단한다. 전체 완료 시 같은 디렉터리의 `summary.json`에
방식별·질문 유형별 지표의 표본 수와 전후 평균, 차이를 기록한다.
