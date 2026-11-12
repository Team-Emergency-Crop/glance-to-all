# RAG 시나리오 일괄 평가

65개 질문과 정답 근거를 구조화한 데이터로 공통 RAG를 실행하고, 저장된 결과를 재채점한다.
Core 환경을 사용하며 Web·Vision·lab 서버 기동은 필요하지 않다. 실제 실행에는 Qdrant와
선택한 검색·생성·판단 API 설정이 필요하다. 새 의존성은 추가하지 않는다.

## 구성

- cases.py: 평가 데이터·KB 해시·근거 청크·작품/전시실 검증.
- runner.py: 공통 검색기/RagService 호출, 독립 대화 분기, 원시 기록.
- metrics.py: 문서 순위 지표와 실제 청크의 AND/OR 근거 충족 계산.
- __main__.py: validate / run / score CLI.
- data/scenario_cases.json: 65개 질문, 선행 조건, 정답 근거, 답변 검토 기준.
- ../tests/test_evaluation*.py: 외부 API 없는 계산·실행·CLI 검사. 아래 명령으로 수동 실행한다.
- [실험 보고서](docs/rag-evaluation-report-2026-11-13.md): 여섯 조합의 지표·목표 달성 여부·검색 지연 비교.

정답 근거와 기대 답변은 모델에 전달하지 않는다. 일반 RAG와 lab은 평가 모듈을 import하지 않는다.
검색 전용과 운영 생성기는 runtime.py의 build_retriever를 공유하며 검색 로직을 복제하지 않는다.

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
RAG_QDRANT_URL=http://localhost:6333 \
uv run --project apps/core --locked --env-file apps/core/.env \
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

## 실제 대화 흐름 실행

```bash
RAG_QDRANT_URL=http://localhost:6333 \
uv run --project apps/core --locked --env-file apps/core/.env \
  python -m glance_core.rag.evaluation run \
  --mode dialogue --retrieval-mode hybrid \
  --retrieval-policy conditional --rewrite-mode conditional \
  --output data/artifacts/knowledge-index/eval-dialogue.jsonl \
  --report data/artifacts/knowledge-index/eval-dialogue-summary.json
```

생성 키와 선택한 검색 키가 필요하고 conditional에는 Jev 키도 필요하다.
키가 없다고 다른 프리셋으로 바꾸지 않는다. CLI 정책 기본값은 always/off이며,
비교 시 정책을 명시하는 것을 권한다.

각 평가 대상마다 새 history를 만들고 문서의 선행 턴을 재현한다. Q2는 intro→Q1 뒤,
E1/E2/P1은 각자의 지정된 분기에서 실행한다. 선행 질문은 다른 대상에서 다시 실행될 수 있으므로
65개 평가 대상이 65회 API 호출을 뜻하지 않는다. 단계마다 실제 생성된 답변만 history에 넣는다.
사전 해설은 우선 사용하고 미적중 시 always/off 실시간 RAG로 돌아간다.
사전 해설 적중은 검색·생성 성공으로 점수화하지 않는다.

전제 확인은 데이터에 명시한 단어 묶음을 검사하는 보수적인 lexical gate다.
의미 판정을 대신하지 않으며 규칙·일치 표현·사람 검토 필요성을 기록한다.
동의어를 놓치거나 부정 문장에서도 단어가 일치할 수 있다. 전제 실패를 맞추려고 재생성하지 않는다.
already_answered 등 의미 판정은 자동 확정하지 않고 review에 미검토 상태로 남긴다.

실행은 순차적이고 턴 제한은 --turn-timeout(기본 120초)이다. 오류·timeout·전제 미충족은
기록하고 다음 독립 사례를 계속한다. 선행 실패가 있으면 후속 질문은 blocked다.
부분 답변은 steps에 보존하지만 완료 history에 넣지 않는다.
실행 결과에 비완료 사례가 있으면 종료 코드 2, 사용자 중단은 130이다.
중단 후 자동 재개·자동 재시도는 제공하지 않는다.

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
지연은 평가 대상 턴 기준이며 선행 턴은 steps에 따로 남는다. 음성 E2E 지연이 아니다.

보고서 review_rubric에는 기대 동작과 근거가 있고 review에는 사람 검토 항목이 있다.
P1의 확인 부분 설명, 미확인 사항 공개, 선택적 해석의 근거성은 자동 의미 채점하지 않는다.
숫자 지표를 답변의 사실성 점수로 읽지 않는다. 기록에는 실제 질문·답변이 포함된다.

## 검증

```bash
uv run --project apps/core --locked python -m unittest discover \
  -s apps/core/src/glance_core/rag/tests -p 'test_evaluation*.py' -v
```

계산은 고정 순위로, 실행 경로는 대역·HTTP MockTransport로 검사한다.
로컬 corpus가 없으면 해당 파일 검증 두 건만 skip한다. 이 단위 테스트는 실제 공급자나 Qdrant를 호출하지 않는다.
실제 지표·답변 품질은 run으로 별도 측정해야 한다.
