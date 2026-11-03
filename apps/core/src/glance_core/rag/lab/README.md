# RAG 실험실

시나리오의 11개 작품에 대해 연결 자료·검색·프롬프트·답변을 확인합니다.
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

서버의 `apps/core/.env`에 `RAG_EMBEDDING_API_KEY`, `RAG_LLM_API_KEY`를 설정하고,
조건부 실행에는 `RAG_DECISION_API_KEY`도 설정합니다. Core 컨테이너에서는
`RAG_QDRANT_URL=http://qdrant:6333`, 호스트에서 Core를 직접 실행하면
`http://localhost:6333`을 사용합니다. 키는 브라우저나 실행 기록으로 보내지 않습니다.

기존 `glance_text_v1` collection이 필요합니다. 시작할 때 모델을 호출하거나 색인을
만들지 않습니다. 상태 조회는 설정 유무와 Qdrant의 모델·차원·거리 계약을 확인하며,
실제 공급자 권한·답변 생성 성공은 실행 결과에서 확인합니다. 설정이 잘못되어도
기존 Core 서버는 기동하고 실험실에서 준비 오류를 표시합니다.

## 사용 흐름

1. 작품을 선택하면 `metadata.record_ids`로 연결된 문서와 청크를 조회합니다.
   이는 전체 연결 자료이며, 질문으로 검색한 근거와 구분합니다.
2. **자동 해설 생성**은 “이 전시품을 짧게 소개해 주세요.”로 실행합니다.
   항상 검색·재작성 끔·Dense 검색을 사용하고, 생성한 해설을 assistant 이력에 남깁니다.
3. **질의응답**은 조건부 검색·재작성을 기본으로 사용합니다. 비교할 때는
   항상 검색·재작성 끔의 기준 방식을 선택합니다. 검색 후보 수와 최종 근거 수는
   서버 설정을 사용하며 기본값은 20개·5개입니다. BM25·Hybrid·reranking은 랩에서 사용하지 않습니다.
4. 대화의 턴을 선택해 실제 Routing 판단·fallback·검색 질의·후보·최종 근거를 봅니다.
   Augmented Prompt에는 모델에 전달한 `instructions`와 `input_text`를 그대로 표시합니다.
   검색을 생략한 경우에도 상태와 이유를 표시합니다.
5. 필요한 기록을 선택하거나 전체 보관 기록을 JSONL로 다운로드합니다.

Jev confidence와 검색 점수는 정답 확률이 아닙니다. 검색된 근거가 있어도 질문의 세부사항을
뒷받침하지 못할 수 있습니다. 시나리오 질문과 기대 답변은 [평가 문서](../../../../../../docs/rag-scenario-test.md)를
참고하되, 패키지의 `scenarios.py`에는 작품·질문만 넣고 기대 답변은 생성 입력에 넣지 않습니다.

## 세션과 기록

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
- 상위 `rag/`: 실제 어댑터와 검색·판단·생성 로직을 재사용합니다. 공통 모듈에서 `lab/`을 import하지 않습니다.
- `main.py`: 라우터·수명 연결만 담당하며 RAG 실험실 주석으로 구분합니다. 기존 음성 경로는 계속 `FakeRag`입니다.

Core용 `open_rag()`도 같은 공통 조립 함수를 사용합니다. `open_rag()`는 기준선 설정 검증과
클라이언트 생성·collection 검사·종료를 담당하고, 실험실은 기존 클라이언트를 공유하며
상태 조회·실행 전에 collection을 확인합니다. Core 연동은 [인수 문서](../../../../../../docs/rag-core-handoff.md)를 참고합니다.

실행 POST는 `run_started`, 단계별 관찰 이벤트, `text_delta`, 종료 이벤트를 한 스트림으로
보냅니다. 모든 이벤트에는 `run_id`, 실행 내 순번 `seq`, `type`, `data`가 있습니다.
`run_finished`, `run_error`, `run_cancelled`를 구분하고 정상 종료 후 HTTP EOF까지 읽습니다.

## 검증과 배포

대역 기반 검사와 실제 연결 검사는 [RAG 테스트 안내](../tests/README.md)를 따릅니다.
Web은 `node apps/web/tests/rag-lab.test.mjs`와 `npm --prefix apps/web run build`로 확인합니다.
시나리오 실행 성공은 답변 품질에 대한 자동 합격 판정이 아닙니다.

Qdrant가 기본 서비스에 포함되어 기존 CD의 `docker compose build --provenance=false`와
`docker compose up -d --wait` 명령으로 함께 실행됩니다. 배포 서버에는 RAG API 설정과
collection이 준비되어 있어야 하며, Qdrant 기동만으로 색인이 생성되지는 않습니다.
또한 실행 중인 `data/qdrant/`를 Git으로 추적하면 DB 파일 변경이 배포 스크립트의
깨끗한 작업 트리 검사와 충돌할 수 있습니다. 이 저장·배포 정책은 별도로 맞춥니다.
