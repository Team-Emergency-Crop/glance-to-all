# 지식 색인 구축

RAG 문서 정제·분할·텍스트 임베딩·색인 갱신을 담당자가 구현할 위치입니다. artwork_id로 작품 카탈로그와 연결합니다.

## Preprocessing

`rag-preprocessing.py`는 [KB 계획](../../docs/knowledge_base.md)에 따라 입력 검증,
문자·출처별 각주 표시 정리, 규칙 기반 품질 검토, 해시·상태 갱신을 수행합니다.
진행률은 `tqdm`으로 표시하며 스크립트 메타데이터에 독립 의존성을 고정했습니다.
Core·Vision 환경은 변경하지 않습니다.

프로젝트 루트에서:

```bash
uv run --script pipelines/knowledge-index/rag-preprocessing.py
```

기본 입력은 `data/raw/documents.jsonl`입니다. 기본 출력은 다음 두 파일입니다.

- `data/artifacts/knowledge-index/documents.preprocessed.jsonl`: 보류 문서도 포함한 정제 결과.
- `data/artifacts/knowledge-index/preprocessing-report.json`: 입력 해시·버전, 행별 오류·변경·보류 사유와 처리 개수.

`--input`, `--output`, `--report`로 경로를 바꿀 수 있습니다. 원본과 같은 출력 경로는 거부하며,
기존 출력이 있으면 실패합니다. 재생성할 때만 `--overwrite`를 명시합니다.
`--dry-run`은 파일 저장 없이 요약을 확인하고, `--no-progress`는 진행률 표시를 끕니다.

검증 오류는 보고서를 남기고 종료 코드 2로 끝나며 부분 정제 파일을 만들지 않습니다.
정제 결과는 원본 ID·메타데이터·수집 이력·`raw_text_hash`를 보존합니다.
`completed`와 `indexable=true`를 모두 만족하는 문서만 후속 청킹에 사용합니다.
자동 검토는 정의된 규칙 범위이며 모든 역사적 사실을 검증했다는 뜻은 아닙니다.
전처리 버전 `rag-preprocessing-v3`는 한국민족문화대백과사전의 `주1`·`주15`와
Wikipedia의 `[1]`·`[87]` 같은 숫자형 인용 표시를 정제 본문에서 제거합니다.
Wikipedia 인용 바로 뒤에 얇은 공백으로 연결된 쪽수(`[1]: 102`)도 함께 제거합니다.
`주1회`·`주2일` 같은 빈도, 연도·수량, `[1, 2]`·`[그림 1]`·`[[1]]`은 보존합니다.
확인된 개별 치환을 먼저 적용하고, 출처가 다른 숫자형 대괄호 표기는 건드리지 않습니다.
원천 JSONL·출처·원문 해시는 유지하며, 정제 결과의 본문 해시와 변경 종류를 보고서에 기록합니다.
각주 제거는 내용을 요약하거나 재작성하지 않으며, 원문 출처의 인용 신뢰성을 검증하지도 않습니다.
알 수 없는 각주·HTML 후보와 기존 보류 상태는 임의로 해제하지 않습니다.
특히 `selected_paragraph_has_no_inline_citation` 등 별도 검토 플래그는 표시 제거로 해제하지 않습니다.
지도 `759_29242`의 두 설명은 사용자 결정에 따라 E2E 실험에 포함합니다.
해당 차이는 정보성 `quality_flags`와 보고서의 `review_notes`에 남기며 단독 보류 사유로 쓰지 않습니다.
다른 문제가 없다면 `indexable=true`가 되며, 이전 결과의 지도 사유만 있는 보류도 해제합니다.

사용자가 확인한 사경의 `1322년(공민왕 22) → 1373년(공민왕 22)` 정정은
이미 바뀐 본문을 역치환했을 때 저장 해시와 일치하는 경우만 허용하고 보고서에 기록합니다.
본문의 연도를 자동으로 바꾸거나 그 밖의 해시 불일치를 허용하지 않습니다.

작품 ID 매핑은 후속 작업으로 두고 `metadata.record_ids`를 그대로 보존합니다.
시연 대상도 미지정 시 기존 상태를 유지합니다. 대상이 정해지면 `--e2e-ids`로
전시품 ID의 JSON 배열 파일을 전달합니다. 빈 목록·중복·미등록 ID는 거부하며,
배경 문서는 연결된 ID의 교집합만 기록하고 문서 자체는 제거하지 않습니다.
청킹·임베딩·Qdrant 적재는 이 스크립트에서 실행하지 않습니다.

테스트 실행:

```bash
uv run --with tqdm==4.67.3 python -m unittest discover -s pipelines/knowledge-index/tests -p test_preprocessing.py -v
```

## Chunking

`rag-chunking.py`는 정제 결과에서 `completed`이고 `indexable=true`인 문서를 선택합니다.
정보성 `quality_flags`나 미설정 E2E 값으로 제외하지 않으며, 전시품·소장품·배경 문서의
경계를 유지합니다. 짧은 문서는 한 청크, 긴 문서는 문단·문장·공백 경계를 우선합니다.
본문은 원문의 정확한 부분 문자열로 저장하고 `start_char`·`end_char`는 Python Unicode
문자 기준 0부터 시작하는 `[start, end)` 범위입니다. 토큰 decode로 본문을 재작성하지 않습니다.

현재 지원 모델은 **OpenAI `text-embedding-3-small`** 이며, `tiktoken`의 `cl100k_base`로
토큰 수를 로컬에서 계산합니다. 별도의 `tokenizer.json`, API 키, 임베딩 API 호출은 필요하지 않습니다.
첫 실행에는 tiktoken이 인코딩 데이터를 다운로드·캐시할 수 있습니다.
필요하면 실행 환경의 `TIKTOKEN_CACHE_DIR`로 캐시 위치를 지정합니다.
인코딩 준비 실패는 보고서에 기록하고 종료 코드 2로 끝납니다.

프로젝트 루트에서 기본값으로 실행할 수 있습니다.

```bash
uv run --script pipelines/knowledge-index/rag-chunking.py
```

모델 기본값은 `--embedding-model text-embedding-3-small`, 입력 한도는 `--model-max-tokens 8192`입니다.
지원하지 않는 모델이나 8,192토큰을 초과하는 모델 한도 설정은 거부합니다.
`--embedding-model-version`은 알고 있는 모델 버전 정보를 기록하는 선택 인자입니다.
청킹 기본값은 `--target-tokens 384 --max-tokens 512 --overlap-tokens 64`이며 실험 시작값입니다.
모델 한도와 청크 상한은 별개이므로 모델이 8,192토큰을 지원해도 청크 상한은 512토큰을 유지합니다.
max는 제목·문맥·선택적인 `--document-prefix`를 포함한 최종 `embedding_text` 전체의 한도입니다.
접두어 기본값은 빈 문자열이고 BOS/EOS 등 합성 special token은 추가하지 않습니다.
본문의 special token 모양 문자열도 일반 텍스트로 계산합니다.
기존 `--tokenizer-json`, `--no-special-tokens` 인자는 제거했습니다.

보고서와 청크 ID에는 tiktoken 버전·인코딩 이름·토큰 처리 방식을 반영합니다.
토큰 계산 방식 변경을 구분하기 위해 청킹 버전은 `rag-chunking-v2`로 올렸습니다.

기본 입출력은 다음과 같습니다.

- 입력: `data/artifacts/knowledge-index/documents.preprocessed.jsonl`
- 청크: `data/artifacts/knowledge-index/chunks.jsonl`
- 보고서: `data/artifacts/knowledge-index/chunking-report.json`

`--input`, `--output`, `--report`, `--overwrite`, `--dry-run`, `--no-progress`를 지원합니다.
오류가 하나라도 있으면 보고서와 종료 코드 2를 남기고 새 부분 청크 파일은 저장하지 않습니다.
청킹 대상이 0건인 경우도 실패로 알립니다. 기존 정상 출력은 별도 경로나 명시적 덮어쓰기로 관리합니다.
부모의 출처·해시는 유지하고 `context_refs`에 실제 사용한 공통 문서의 필드만 추가합니다.
청크 본문·임베딩 입력 해시, 결정적 청크 ID, 최종 토큰 수와 문서별 처리 개수를 기록합니다.
제목이 너무 길면 실패하고, 선택 속성을 생략한 경우에는 보고서에 그 필드를 기록합니다.
실제 임베딩 API 호출은 아래 `rag-embedding.py` 단계에서 수행하며 Qdrant 적재는 후속 작업입니다.
각 청크의 `embedding_text`를 그대로 전달하고, 사용자 질문도 동일 모델·차원으로 임베딩합니다.
모델 기본 출력 차원 1,536을 사용할 경우 Qdrant 벡터 크기도 1,536으로 맞춥니다.

모델 인코딩·차원은 [OpenAI 공식 임베딩 가이드](https://developers.openai.com/api/docs/guides/embeddings),
입력 한도는 [Embeddings API 규격](https://developers.openai.com/api/reference/resources/embeddings/methods/create)을 따릅니다.

파이프라인 테스트를 함께 실행하려면:

```bash
uv run --with tqdm==4.67.3 --with tiktoken==0.13.0 python -m unittest discover -s pipelines/knowledge-index/tests -v
```

테스트의 문자 단위 대역은 분할·보존 규칙만 검사합니다. tiktoken 어댑터 검사는 작은 바이트
인코딩을 주입하므로 다운로드가 필요하지 않으며 실제 임베딩 모델의 검색 품질 검증을 대신하지 않습니다.

## Embedding

`rag-embedding.py`는 `chunks.jsonl`의 `embedding_text`를 OpenAI `text-embedding-3-small`에
전달하고, 기본 1,536차원 벡터를 저장합니다. 스크립트의 독립 의존성은
`openai==3.24.0`, `tiktoken==0.13.0`, `tqdm==4.67.3`이며 Core·Vision 환경은 바꾸지 않습니다.
입력 검증과 임베딩 생성 진행률을 `tqdm`으로 표시합니다.

로컬 `pipelines/knowledge-index/.env`에는 다음 환경변수를 설정합니다. 이 파일은 기존
`.gitignore`로 제외됩니다. 키를 코드·보고서·공유용 파일에 넣지 않습니다.

```dotenv
OPENAI_API_KEY=실제_API_키
```

프로젝트 루트에서 실행합니다. `.env`는 `uv --env-file`이 읽고, 스크립트는 환경변수만 사용합니다.

```bash
uv run --env-file pipelines/knowledge-index/.env \
  --script pipelines/knowledge-index/rag-embedding.py
```

실제 API 호출 전에 입력 검증과 요청 계획만 확인하려면 다음 명령을 사용합니다.
키·API 호출·산출물 저장은 필요하지 않습니다. uv 의존성 설치나 tiktoken 최초 캐시는
네트워크를 사용할 수 있습니다.

```bash
uv run --script pipelines/knowledge-index/rag-embedding.py --dry-run
```

기본 입력과 출력은 모두 `data/artifacts/knowledge-index/` 아래에 있습니다.

| 파일 | 역할 |
| --- | --- |
| `chunks.jsonl` | 입력 청크와 임베딩할 문자열, 원래 본문·메타데이터 |
| `chunking-report.json` | 입력 파일 해시, 청킹 모델·토크나이저·길이 설정 검증 |
| `embeddings.jsonl` | 전체 성공 후 저장하는 청크별 벡터 결과 |
| `embedding-checkpoint.json` | 성공 배치마다 갱신하는 입력 해시별 벡터 캐시와 확인된 누적 사용량 |
| `embedding-report.json` | 실행 상태, 설정·입력 해시, 청크별 처리 상태, 사용량·오류 |

`embeddings.jsonl`의 한 줄은 아래 형식입니다. 예시의 벡터 배열은 축약했으며 실제 배열에는
`dimensions`만큼의 숫자가 들어갑니다. 모델 버전이 미지정이면 `null`이고,
청킹의 버전 표기는 기록용으로 이어받으며 OpenAI 모델 alias의 내부 버전을 고정하지는 않습니다.

```json
{"schema_version":"gta-embedding-v1","embedding_version":"rag-embedding-v1","chunk_id":"chunk:...","embedding_text_hash":"...","embedding_model":"text-embedding-3-small","embedding_model_version":null,"dimensions":1536,"embedding":[0.012,-0.034,0.056]}
```

처리 규칙은 다음과 같습니다.

- 청킹 보고서의 출력 SHA-256과 현재 청크 파일을 대조하고, 청크 ID 중복·본문 해시·정제 상태를
  검증합니다. `tiktoken/cl100k_base`로 토큰 수를 다시 계산하여 저장값과 청킹 상한도 확인합니다.
  입력 오류가 있으면 유효한 일부 청크만 API에 보내지 않습니다.
- `completed`와 `indexable=true`인 청크를 처리합니다. 정보성 `quality_flags`나 E2E 미지정으로
  제외하지 않으며, 본문·제목·기존 청킹 결과를 수정하지 않습니다.
- 기본 배치는 최대 64개 입력·합계 24,000토큰입니다. API 한도인 개별 8,192토큰,
  요청당 2,048개 입력·합계 300,000토큰을 넘는 설정은 허용하지 않습니다.
  프로젝트 청킹 상한은 청킹 보고서의 값을 유지합니다.
- 같은 모델·차원·버전 설정에서 `embedding_text_hash`가 같으면 요청을 공유합니다.
  서로 다른 `chunk_id`는 결과에서도 각각 한 줄로 보존합니다.
- 응답 `index`로 입력과 벡터를 연결하고 모델·벡터 수·차원·유한수·영벡터 여부를 검사합니다.
  반환 배열의 순서는 가정하지 않습니다.
- 재시도는 OpenAI SDK 한 곳에서 수행합니다. 기본 제한 시간은 요청당 60초,
  추가 재시도는 최대 3회입니다. 재시도 후에도 실패하면 이후 배치를 중단하며,
  해당 배치의 모든 청크 ID를 `failed`, 아직 시도하지 않은 청크를 `pending`으로 보고합니다.
- API 오류는 종류·HTTP 상태와 함께 키를 마스킹한 상세 메시지·오류 코드·요청 ID를 기록합니다.
  원본 요청 헤더·응답 객체는 기록하지 않습니다. 403 오류가 발생하면 보고서의 상세 메시지로
  모델 접근 제한, 임베딩 요청 권한, 프로젝트 불일치 등을 확인합니다.
  사용량은 검증된 응답으로 확인한 값이며, 타임아웃·재시도의 실제 과금 전체를 보장하지 않습니다.

중단·실패 후 성공 벡터를 재사용하려면 같은 명령에 `--resume`을 추가합니다.

```bash
uv run --env-file pipelines/knowledge-index/.env \
  --script pipelines/knowledge-index/rag-embedding.py --resume
```

`--resume`은 체크포인트의 모델·차원·버전을 확인한 뒤 미완료 입력만 요청하고,
최종 결과·보고서를 갱신합니다. 입력 파일이나 청크 ID가 바뀌어도 같은 임베딩 입력 해시는
재사용할 수 있습니다. 캐시에는 이전 입력의 벡터도 남지만 최종 JSONL은 현재 입력 청크만 포함합니다.
`confirmed_usage_this_run`은 이번 실행, `confirmed_usage_cache_total`은 체크포인트에 누적된
검증 응답의 사용량이며 이전 입력의 사용량도 포함할 수 있습니다.

기존 산출물이 있으면 기본 실행은 중단합니다. `--overwrite`는 체크포인트를 재사용하지 않고
다시 생성하므로 API를 다시 호출합니다. `--resume`과 동시에 사용할 수 없습니다.
키 누락·입력 오류 등으로 체크포인트 없이 실패 보고서만 생겼다면 원인을 고친 뒤
`--overwrite`로 실행하거나 새 출력 경로를 지정합니다.

최종 `embeddings.jsonl`은 전체 성공 후에만 게시합니다. 기존 정상 결과가 있는 재실행이 실패하면
그 파일은 유지되므로 파일 존재만으로 이번 실행의 성공을 판단하지 않습니다.
보고서의 `status=completed`, `output_published=true`, 입력·출력 해시를 함께 확인합니다.
체크포인트·출력·보고서는 파일별 원자 교체이며 여러 파일 전체가 하나의 트랜잭션은 아닙니다.
같은 출력 경로에서 여러 프로세스를 동시에 실행하지 않습니다.

주요 옵션은 `--input`, `--chunking-report`, `--output`, `--checkpoint`, `--report`,
`--dimensions`, `--batch-size`, `--batch-max-tokens`, `--timeout`, `--max-retries`,
`--resume`, `--overwrite`, `--dry-run`, `--no-progress`입니다.
`--chunking-report`를 생략하면 입력과 같은 폴더의 `chunking-report.json`을 사용합니다.
`--dimensions`는 1~1,536을 지원하며 변경하면 질의 임베딩과 후속 Qdrant 설정도 맞춰야 합니다.
일반 실패는 종료 코드 2, Ctrl+C 중단은 130입니다. 강제 종료 시 보고서가 `running`에 남아도
성공 배치가 체크포인트에 있으면 `--resume`으로 이어갈 수 있습니다.

임베딩 테스트는 아래처럼 실행합니다. SDK·API 클라이언트와 토큰 계산기를 대역으로 주입하므로
실제 키·외부 API 호출 없이 응답 순서, 중복 입력, 실패 후 재개, 잘못된 입력·벡터를 검사합니다.

```bash
uv run --with tqdm==4.67.3 python -m unittest discover \
  -s pipelines/knowledge-index/tests -p test_embedding.py -v
```

## Qdrant 실행과 Indexing

루트 `compose.yaml`의 `qdrant` 서비스는 기본 실행에 포함됩니다.
Qdrant만 실행하려면 프로젝트 루트에서 다음 명령을 사용합니다.

```bash
docker compose up -d qdrant
curl --fail http://localhost:6333/readyz
```

Qdrant 이미지와 스크립트 클라이언트는 각각 `qdrant/qdrant:v1.20.0`, `qdrant-client==1.20.0`을
사용합니다. 로컬 REST 포트는 `127.0.0.1:6333`에만 공개하며, `data/qdrant/`를 컨테이너의
`/qdrant/storage`에 bind mount합니다. `data/artifacts/knowledge-index/`의 JSONL은 적재 입력이고
Qdrant가 관리하는 DB 파일과 구분합니다. 저장 파일을 직접 수정하지 않습니다.
대시보드는 `http://localhost:6333/dashboard`입니다.

전체 서비스는 `docker compose up -d`, 개발용 설정은
`docker compose -f compose.yaml -f compose.dev.yaml up -d`로 실행합니다.
Core 컨테이너에서는 `http://qdrant:6333`, 로컬 스크립트에서는
`http://localhost:6333`으로 접속합니다.

`rag-indexing.py`는 청크·임베딩·완료 보고서를 검증한 뒤 Collection 생성, payload 인덱스 생성,
배치 upsert와 전체 적재 검증을 수행합니다. 기존 벡터를 사용하므로 OpenAI 키나 API 호출은
필요하지 않습니다. 독립 의존성은 `qdrant-client==1.20.0`, `kiwipiepy==0.24.1`,
`tqdm==4.67.3`입니다. Kiwi는 `--with-bm25`를 사용할 때만 모델을 초기화합니다.

```bash
# 서버 연결·파일 저장 없이 전체 입력과 point 구성을 먼저 검증합니다.
uv run --script pipelines/knowledge-index/rag-indexing.py --dry-run

# 실행 중인 Qdrant에 Collection을 생성하고 적재합니다.
uv run --script pipelines/knowledge-index/rag-indexing.py
```

기본 설정과 산출물은 다음과 같습니다.

| 항목 | 기본값 |
| --- | --- |
| 청크 입력 | `data/artifacts/knowledge-index/chunks.jsonl` |
| 벡터 입력 | `data/artifacts/knowledge-index/embeddings.jsonl` |
| 완료 보고서 입력 | `data/artifacts/knowledge-index/embedding-report.json` |
| 색인 보고서 출력 | `data/artifacts/knowledge-index/indexing-report.json` |
| Collection | `glance_text_v1` |
| 벡터 구성 | 이름 없는 dense vector, 임베딩 보고서의 차원(현재 1,536), Cosine |
| 배치 / 요청 제한 시간 | 64 points / 30초 |

입력 파일은 `chunk_id`로 결합하고 `embedding_text_hash`를 대조합니다. 보고서에 기록된
청크·벡터 파일 SHA-256과 완료 개수도 일치해야 합니다. 입력 오류가 있으면 서버에 연결하지 않습니다.
Point ID는 고정 namespace와 `chunk_id`로 만든 UUID5입니다. 같은 벡터를 공유하는 청크도
별도 point를 유지합니다. 실제 point 개수는 입력 청크와 실행 보고서에서 확인합니다.

### Qdrant point와 chunk payload

각 청크는 `id`, `vector`, `payload`를 가진 Qdrant point 하나로 저장합니다.
`id`는 위에서 만든 UUID5이고, `vector`는 실제 임베딩 숫자 배열입니다.
`payload`는 `chunks.jsonl`의 청크 전체에 `embedding`과 `indexing_version`을 더한 구조입니다.
**`payload.embedding`에는 모델 정보만 저장하며, 벡터 배열은 point의 `vector`에 따로 저장합니다.**

Payload의 필드와 `embedding` 내부 값은 다음과 같습니다. 표는 저장 구조를 설명하며,
입력 청크에 있는 추가 필드도 그대로 보존합니다.

| 필드 | 저장하는 값과 의미 |
| --- | --- |
| `schema_version` | 청크 스키마인 `gta-chunk-v1`을 유지합니다. |
| `chunk_id`, `parent_doc_id`, `chunk_index` | 원래 청크 ID, 부모 문서 ID, 문서 안에서 0부터 시작하는 청크 순번입니다. Qdrant UUID와 별도로 원래 `chunk_id`도 보존합니다. |
| `doc_type`, `title`, `section_title` | `exhibit` 또는 `background`, 부모 문서 제목, 절 제목입니다. 현재 청킹 구현의 `section_title`은 `null`입니다. |
| `start_char`, `end_char` | 부모의 정제 본문에서 청크가 차지하는 `[start, end)` 범위입니다. Python Unicode 문자 기준이며 바이트나 토큰 위치가 아닙니다. |
| `text` | 정제 본문에서 나눈 근거 구간입니다. 부모 본문의 정확한 부분 문자열을 보존합니다. |
| `embedding_text` | 제목·확인된 문맥·청크 본문을 합쳐 실제 임베딩에 사용한 문자열입니다. |
| `metadata` | 출처, 전시품 연결 ID, 언어, 속성, 전시실, E2E 시연 대상 상태입니다. 아래 표처럼 중첩 객체로 보존합니다. |
| `provenance` | 원본 참조, 부모 본문 해시, 전처리 상태와 생성·수집 이력입니다. 청킹에서 사용한 문맥 참조도 포함합니다. |
| `text_hash`, `embedding_text_hash` | 각각 청크의 `text`와 `embedding_text`에 대한 UTF-8 SHA-256입니다. |
| `embedding_token_count` | 최종 `embedding_text`를 청킹 단계의 토크나이저로 계산한 토큰 수입니다. |
| `chunking_version`, `embedding_template_version` | 청킹·문맥 구성 규칙 버전입니다. 현재는 `rag-chunking-v2`, `gta-embedding-context-v1`입니다. |
| `embedding.model` | 임베딩 모델 식별자입니다. 현재는 `text-embedding-3-small`입니다. |
| `embedding.model_version` | 임베딩 보고서의 모델 버전 표기를 이어받습니다. 버전을 지정하지 않았으면 `null`입니다. |
| `embedding.dimensions` | 임베딩 벡터의 차원입니다. 기본값은 `1536`이며 실제 임베딩 보고서의 값을 저장합니다. |
| `indexing_version` | 적재 규칙 버전입니다. 현재는 `rag-indexing-v1`입니다. |

`metadata`에는 부모 문서의 다음 값을 유지합니다.

| 필드 | 저장하는 값과 의미 |
| --- | --- |
| `source`, `source_url`, `source_title` | 자료원 이름·원문 URL·원문 제목입니다. URL이나 원문 제목이 없으면 `null`을 유지합니다. |
| `text_language`, `source_language` | 본문 언어와 참고한 원문 언어입니다. 현재 본문은 `ko`이며 원문 언어가 없으면 `null`입니다. |
| `content_kind` | `museum_description`, `user_provided_text`, `source_based_korean_summary` 중 본문의 성격을 나타내는 값입니다. |
| `record_ids` | 관련 전시품 ID의 문자열 배열입니다. 작품별 검색 범위를 제한할 때 `metadata.record_ids`로 필터링합니다. |
| `entity_ids`, `knowledge_ids` | 배경 지식의 엔터티·출처별 본문 식별자입니다. 전시품 문서는 빈 배열을 유지합니다. |
| `qualifier` | 동음이의어를 구분하는 한정어이며, 없으면 빈 문자열입니다. |
| `attributes` | 국적/시대·재질 등 제공된 전시품 속성입니다. 빈 객체를 허용하며 배경 문서는 `{}`를 유지합니다. |
| `rooms` | 관련 전시품의 전시관·전시실을 담은 객체 배열입니다. 각 항목의 `gallery`, `room`을 보존합니다. |
| `e2e_selection_status`, `is_e2e_exhibit`, `e2e_record_ids` | 시연 대상 설정 상태, 전시품의 대상 여부, 연결된 시연 전시품 ID 배열입니다. 미설정이면 `unconfigured`, `null`, `[]`를 유지하며 비대상 확정으로 해석하지 않습니다. |

Payload에 `artwork_id`를 임의로 만들지는 않습니다. Core의 `artwork_id`와 KB의
`record_ids` 연결은 런타임의 명시적인 매핑에서 처리합니다. 배경 문서가 특정 전시품과
연결되어 있어도 그 문서의 모든 사실이 해당 전시품 자체의 사실이라는 뜻은 아닙니다.

`provenance`는 부모 문서의 처리 이력을 복사하고, 청킹에 사용한 문맥 참조를 추가합니다.

| 필드 | 저장하는 값과 의미 |
| --- | --- |
| `raw_text_hash`, `text_hash` | 정제 전 부모 본문과 현재 정제된 부모 본문 전체의 SHA-256입니다. **`payload.provenance.text_hash`는 부모 문서 전체, `payload.text_hash`는 청크 본문**의 해시입니다. |
| `preprocessing_status`, `preprocess_version`, `indexable` | 전처리 상태·규칙 버전·색인 가능 여부입니다. 적재 대상은 `completed`이면서 `indexable=true`인 청크입니다. |
| `quality_flags` | 검토 과정에서 남긴 품질 표시입니다. 정보성 플래그도 있으므로 빈 배열이어야만 적재되는 것은 아닙니다. |
| `context_refs` | 임베딩 문맥에 실제 사용한 공통 문서의 `doc_id`와 필드 경로입니다. 제목·속성 등의 출처를 추적합니다. |
| `raw_refs`, `input_file`, `input_file_sha256`, `conversion_version` | 입력에 있는 원본 필드 참조와 공통 문서 생성 이력을 보존합니다. 이 경로의 파일을 인덱싱 때 다시 읽지는 않습니다. |

문서별로 존재하는 `images`, `licenses`, `fetched_at`, `collector_errors`, `mapping_note`,
`source_access`, `retrieved_on` 등의 선택 정보도 그대로 보존합니다. 모든 문서에 이 필드가
있는 것은 아니며, `images`의 URL·경로를 보존하는 것이 이미지 파일 자체를 저장한다는 뜻은 아닙니다.
공통 문서의 필드 정의는 [KB 구축 안내](../../docs/knowledge_base.md)를 참고하세요.

필터용 keyword 인덱스는 `chunk_id`, `parent_doc_id`, `doc_type`, `metadata.record_ids`,
`metadata.rooms[].gallery`, `metadata.rooms[].room`에 생성합니다. 전시실 검색은 `metadata.rooms`의
같은 배열 원소에서 전시관과 전시실이 모두 일치하도록 nested 필터를 사용합니다.
기존 payload에 위치가 있으면 재임베딩 없이 전시실 검색을 사용할 수 있으며, 위치 인덱스는
기존 컬렉션에 추가할 수 있습니다. 현재 작품의 연결 자료 조회에는 `metadata.record_ids`를 사용합니다.
나머지 필드도 payload에 저장되지만 모두 별도 인덱스를 만드는 것은 아닙니다.
Collection metadata의 `glance_index`에는 모델·차원·거리·UUID 규칙을 기록하며,
이 값은 개별 청크 payload 바깥의 Collection 단위 설정입니다.

### 영속 BM25 색인

`--with-bm25`는 기존 Dense 벡터와 같은 point에 검색용 payload를 추가하고, Qdrant 1.20의
BM25 scoring이 활성화된 full-text 인덱스를 만듭니다. 서버 재시작 때 전체 문서를 다시
토큰화하지 않습니다. 처음 비교할 때는 기존 Dense Collection을 보존하고 새 컬렉션에 적재합니다.

```bash
# 모델 API·Qdrant 호출이나 파일 저장 없이 실제 Kiwi 입력 구성을 확인합니다.
uv run --script pipelines/knowledge-index/rag-indexing.py --with-bm25 --dry-run

# 기존 chunks.jsonl·embeddings.jsonl을 재사용합니다. Dense 임베딩 API는 호출하지 않습니다.
uv run --script pipelines/knowledge-index/rag-indexing.py \
  --with-bm25 --collection glance_text_hybrid_v1 \
  --report data/artifacts/knowledge-index/hybrid-indexing-report.json
```

문서 적재와 질문은 [공통 lexical 모듈](../../apps/core/src/glance_core/rag/lexical.py)의 규칙을
사용합니다. 제목과 검색용 본문을 NFC·공백 정규화한 뒤 Kiwi 내용어·숫자·한자 토큰을 사용합니다.
문서의 반복 단어를 제거하지 않으며 조사·어미·문장부호는 검색 토큰에서 제외합니다.
Kiwi는 최초 사용 시 한 번 준비하고, 같은 인스턴스의 분석을 직렬화합니다. 비동기 질의는
공유 processor의 gate를 사용합니다. 요청이 취소돼도 실제 thread가 끝날 때까지 gate를 유지하여
취소를 반복해도 실행 풀에 분석 작업이 계속 쌓이지 않게 합니다. processor 한 개는 하나의 event loop에서 공유합니다.

| 추가 payload | 의미 |
| --- | --- |
| `bm25_source_text` | 토큰화 전 제목·검색용 본문. 원문과 분리한 파생 문자열 |
| `bm25_text` | Kiwi 토큰을 공백으로 연결한 문자열 |
| `bm25` | 규칙 버전, 원문·검색 문자열·토큰 문자열 해시, 토큰 수, 적용한 번역 규칙 ID, 미승인 한자-only 후보 여부 |

원래 `text`, `embedding_text`, `text_hash`, `embedding_text_hash`, 청크 ID·출처·Dense 벡터는
유지합니다. 사용자 확인을 받은 벼루 추가 설명만 [승인 규칙](../../apps/core/src/glance_core/rag/lexical_overrides.json)의
문서 ID와 원문 해시가 일치할 때 한국어 검색 표현을 사용합니다. 한글·한자 혼용 본문은
일괄 번역하지 않으며, 새로 발견한 한자-only 본문은 원문을 유지하고 보고서의 검토 후보에 남깁니다.
승인 규칙 대상의 원문이 바뀌면 과거 번역을 적용하지 않고 적재 전에 오류로 알립니다.

Qdrant는 `bm25_text`에 `text/whitespace` 인덱스를 사용합니다. 소문자화는 공통 모듈에서
수행하고 서버의 stemming·stopwords는 사용하지 않습니다. 토큰 길이는 1~512자로 맞추며,
512자를 넘는 토큰을 조용히 버리지 않고 입력 오류로 처리합니다.

Collection metadata의 `glance_bm25`는 Kiwi·모델 패키지 버전, 토큰화·입력 템플릿 버전,
승인 규칙 해시, full-text 인덱스 설정을 담습니다. `glance_bm25_corpus`에는 입력 청크·벡터 파일
해시와 point 수, `status`를 기록합니다. 적재 직전 `building`으로 설정하고 전체 point·벡터·payload와
정확한 개수를 검증한 뒤에만 `ready`로 공개합니다. 실패하면 `building`으로 남아 BM25 실행을 막으며,
같은 입력으로 재실행하면 검증을 이어갈 수 있습니다. 이 정보는 기존 Dense 계약인 `glance_index`와 독립적입니다.
BM25 모드는 준비된 필드·인덱스·계약을 검사하고, Dense 모드는 기존 Dense-only 컬렉션도 사용할 수 있습니다.

이미 BM25가 있는 컬렉션에는 `--with-bm25` 없는 Dense-only upsert를 거부합니다. payload 전체를
덮어쓰는 재적재가 BM25 필드를 지우지 않도록 하기 위한 조건입니다. 같은 입력으로 다시 실행하면
전체 BM25 payload를 재현하여 검증하고, 토크나이저·승인 규칙·입력 해시가 바뀌면 새 컬렉션을 요구합니다.
완료 보고서를 확인한 뒤 실험실의 `RAG_QDRANT_COLLECTION`을 새 컬렉션으로 전환합니다.

### 적재 검증과 재실행

기존 Collection은 이 계약과 벡터 설정이 같을 때만 재사용합니다. 현재 입력에 없는 이전 point가
하나라도 있으면 적재 전에 중단합니다. 청킹 변경으로 ID가 바뀌었다면 `--collection glance_text_v2`
처럼 새 Collection에 적재합니다. 기존 Collection을 자동 삭제하거나 이전 point를 조용히 섞지 않습니다.

배치별 `wait=True`로 적재 완료를 확인하고, 같은 ID의 payload와 정규화된 벡터를 다시 조회합니다.
Cosine 정규화·float32 반올림은 오차를 허용하여 비교하고, payload는 정확히 비교합니다.
마지막에는 Collection의 정확한 point 개수도 확인합니다. 작은 데이터셋에서는 Qdrant의
`indexed_vectors_count`가 전체 point 수와 다를 수 있으므로 완료 판정은 이 값에 의존하지 않습니다.

실패·중단 후에는 같은 입력과 Collection으로 아래처럼 재실행합니다.

```bash
uv run --script pipelines/knowledge-index/rag-indexing.py --overwrite
```

**여기서 `--overwrite`는 로컬 색인 보고서 갱신만 허용하며, Collection 삭제를 뜻하지 않습니다.**
전체 입력을 같은 UUID로 다시 upsert하므로 부분 적재 이후에도 중복 point가 생기지 않습니다.
임베딩 단계의 `--overwrite`와 의미가 다르며, 색인 단계에는 `--resume`이 없습니다.
API 타임아웃은 서버에서 적용됐는지 불확실할 수 있지만 같은 ID 재실행으로 처리할 수 있습니다.
적재 전체가 하나의 트랜잭션은 아니므로 실패 시 일부 point가 남을 수 있습니다.
보고서가 `completed`이고 `verified_points`·`collection_points`가 입력 개수와 같을 때 완료입니다.
같은 Collection에 여러 색인 프로세스를 동시에 실행하지 않습니다.

옵션은 `--chunks`, `--embeddings`, `--embedding-report`, `--report`, `--url`, `--collection`,
`--with-bm25`, `--batch-size`, `--timeout`, `--overwrite`, `--dry-run`, `--no-progress`입니다.
`--embedding-report`를 생략하면 임베딩 파일과 같은 폴더에서 찾습니다.
서버 주소는 `QDRANT_URL` 환경변수 또는 `--url`로 지정할 수 있습니다.
Compose의 호스트 포트를 바꿀 때는 `QDRANT_PORT`와 스크립트의 접속 주소를 함께 맞춥니다.
외부 인증 서버에 연결할 경우에만 `QDRANT_API_KEY`를 환경변수로 전달합니다.
일반 실패는 종료 코드 2, Ctrl+C 중단은 130입니다.

테스트는 Qdrant 대역으로 입력 오류, 중복 문자열 보존, Collection 호환성, 오래된 ID 감지,
실패 후 재실행, Cosine 정규화 후 검증을 검사합니다. 실제 서버나 API 키는 필요하지 않습니다.

```bash
uv run --with tqdm==4.67.3 python -m unittest discover \
  -s pipelines/knowledge-index/tests -p test_indexing.py -v
```

Qdrant만 중지할 때는 `docker compose stop qdrant`를 사용합니다.
볼륨까지 제거하는 `docker compose down -v`는 DB 데이터도 삭제하므로 재사용하려면 사용하지 않습니다.
현재 적재는 검색 가능한 DB를 만드는 단계이며, 후속 Core RAG 구현과 실제 질문을 통한 검색 품질
검증은 별도로 진행합니다. 질의 임베딩에도 문서와 같은 모델·차원을 사용해야 합니다.

동작 기준은 [Qdrant Collection API](https://api.qdrant.tech/v-1-19-x/api-reference/collections/create-collection),
[point upsert](https://qdrant.tech/documentation/manage-data/points/),
[Compose 프로필](https://docs.docker.com/compose/how-tos/profiles/)을 참고합니다.
