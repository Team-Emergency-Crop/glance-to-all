# Knowledge Base 구축 안내 — documents.jsonl부터 시작하기

**원본 `documents.jsonl`의 형식과 전처리·청킹·임베딩·Qdrant 적재 흐름을 설명하는 안내 문서**입니다.

- 개인적으로 수집·정리한 전시품 설명과 주변 지식을 공통 형식의 `documents.jsonl`로 준비했습니다. [지식 색인 파이프라인](../pipelines/knowledge-index/README.md)이 이 파일을 입력으로 전처리·청킹·임베딩·Qdrant 적재를 수행합니다.
- 원본 `documents.jsonl`은 **본문을 정제하지 않고 구조만 통일한 입력**입니다. 정제 결과와 보고서는 별도 산출물로 저장합니다.
- 원본 `documents.jsonl`은 보존하고, 정제·검토한 문서에서 청크를 만든 다음 임베딩을 진행합니다.
  - 실행 옵션·모델·청크 크기·출력 경로는 [파이프라인 안내](../pipelines/knowledge-index/README.md)를 따릅니다. 실제 데이터 버전과 파일 해시는 각 실행 보고서로 확인합니다.

## 1. 입력과 전체 흐름

입력은 원본 `documents.jsonl`입니다. 파이프라인은 정제 문서·청크·임베딩·색인 보고서를 순서대로 만들고, Core RAG는 적재된 Qdrant 컬렉션을 사용합니다. 이 문서는 원본 데이터 형식과 처리 단계의 의미를 설명합니다.

전처리·청킹·임베딩은 `documents.jsonl`의 본문·메타데이터·처리 상태를 사용합니다. 각 결과는 `doc_id`를 통해 입력 문서에 연결하며, 데이터 생성 이전의 파일이나 개인 작업 환경을 처리 과정의 필수 입력으로 두지 않습니다.

```text
documents.jsonl
        │
        ▼
입력 검증 → 본문 정제·내용 검토 → 처리 상태·해시 갱신
        │                         └─ 처리·검토 기록
        ▼
검토 완료·인덱싱 대상 문서
        │
        ▼
문서별 청킹 + 제목·짧은 문맥 구성 → 청크 목록
        │
        ▼
각 청크의 embedding_text → 임베딩 모델 → 각 청크의 벡터
        │
        ▼
벡터 + 본문·메타데이터·원본 참조 → Qdrant
```

2026-10-30 실제 파일 확인 기준으로 **270행, 고유 `doc_id` 270개**입니다.

| 문서 종류 | 개수 | `doc_type` |
| --- | ---: | --- |
| 전시품의 상설전시 설명 | 92 | `exhibit` |
| 연결 소장품의 추가 설명 | 27 | `exhibit` |
| 주변 지식 | 151 | `background` |

이는 92개 전시품에 대한 자료이며, 270개 전시품이나 270개 청크를 뜻하지 않습니다. 상설전시 설명과 소장품 설명은 출처가 달라 별도 문서로 유지합니다.

- 주변 지식의 출처는 한국민족문화대백과사전 90개, Wikipedia 60개, KHM 1개입니다.

## 2. documents.jsonl의 형태

UTF-8 JSONL이며 **한 줄에 JSON 객체 하나**를 저장합니다. 본문 속 줄바꿈은 JSON 문자열 안에서 `\n`으로 표현되며, 아래 예시는 읽기 쉽도록 들여쓴 내용입니다.

### 공통 필드

| 필드 | 의미와 팀에서의 처리 |
| --- | --- |
| `schema_version` | 현재 `gta-document-v1` |
| `doc_id` | 문서 고유 ID. 정제하면서 다시 만들지 않음 |
| `doc_type` | `exhibit` 또는 `background`. 엔터티의 인물·기법 같은 유형과는 별개 |
| `title` | 전시품명 또는 검색용 개념명. 한정어가 있으면 `숙종 (고려)`처럼 포함 |
| `text` | 현재는 원문. 팀에서 정제한 뒤에는 정제 본문. 아직 임베딩 입력이 아님 |
| `metadata` | 출처·전시품 연결·속성·E2E 상태 |
| `provenance` | 원본 필드 참조·해시·처리 상태와 선택적인 수집 정보 |

- `doc_id`는 `exhibit:{record_id}:description`, `exhibit:{record_id}:collection_description`, `background:{knowledge_id}` 중 하나입니다.
- 전시품 ID와 지식 ID는 서로 다른 식별자이며, 숫자로 변환하거나 제목으로 대체하지 않습니다.

| `metadata` 안의 필드 | 의미 |
| --- | --- |
| `source`, `source_url`, `source_title` | 본문 자료원 이름·원문 URL·원문 제목. URL과 원문 제목은 `null` 허용 |
| `text_language`, `source_language` | 본문 언어와 참고한 원문 언어. 현재 본문은 모두 `ko`; 원문 언어가 없으면 `null` |
| `content_kind` | `museum_description`, `user_provided_text`, `source_based_korean_summary` |
| `record_ids` | 관련 전시품 ID 배열. 배경 지식의 모든 사실이 해당 전시품의 사실이라는 뜻은 아님 |
| `entity_ids`, `knowledge_ids` | 배경 지식의 엔터티·출처별 본문 식별자. 전시품 문서는 빈 배열 |
| `qualifier` | 동음이의어 구분용 한정어. 없으면 빈 문자열 |
| `attributes` | 전시품의 국적/시대·재질 등 원래 속성. 빈 객체 허용; 배경 문서는 `{}` |
| `rooms` | 관련 전시품의 전시관·전시실. 긴 전시실 소개는 포함하지 않음 |
| `e2e_selection_status`, `is_e2e_exhibit`, `e2e_record_ids` | 실제 시연 대상의 설정 상태·전시품 여부·연결된 시연 전시품 ID |

- `provenance.raw_text_hash`는 정제 전 본문, `text_hash`는 현재 본문의 UTF-8 SHA-256입니다.
- `context_refs`에는 이후 임베딩 문맥에 사용한 공통 문서의 ID와 필드 경로를 기록합니다. `raw_refs`, `input_file`, `input_file_sha256`, `conversion_version` 등 기존 생성 이력은 보존하되, 이 필드에 기록된 파일을 다시 읽는 과정을 전제로 하지 않습니다.

- 선택 필드에는 `images`, `licenses`, `fetched_at`, `collector_errors`, `mapping_note`, `source_access`, `retrieved_on` 등이 있습니다. 정제 과정에서 보존하되 본문에 자동으로 붙이지 않습니다.

### 전시품 문서 예시

실제 문서에서 `attributes` 일부와 생성 이력·이미지·조회 시각 등을 생략하고 후속 처리에 필요한 주요 필드를 표시했습니다. **본문과 본문 해시는 실제 값**이며, 예시에서 생략한 필드를 실제 파이프라인에서 삭제하라는 뜻은 아니다.

```json
{
  "schema_version": "gta-document-v1",
  "doc_id": "exhibit:759_9256:description",
  "doc_type": "exhibit",
  "title": "청자로 만든 기와",
  "text": "고려 시대에 건물 지을 때 사용한 청자 기와입니다. 『고려사』에는 의종 11년(1157)에 “양이정을 짓고 그 지붕을 청자로 이었다”는 기록이 있는데, 그것이 바로 청자 기와였을 것으로 추정됩니다. 수막새 면에는 두 겹의 원 테두리를 오목새김으로 표현했고, 바깥 테두리에 연밥무늬와 안쪽 테두리에 모란무늬를 돋을새김으로 표현했습니다.",
  "metadata": {
    "source": "국립중앙박물관",
    "source_url": "https://www.museum.go.kr/MUSEUM/contents/M0201040100.do?showHallId=759&relicId=9256&schM=view",
    "source_title": "청자로 만든 기와",
    "text_language": "ko",
    "source_language": "ko",
    "content_kind": "museum_description",
    "record_ids": ["759_9256"],
    "entity_ids": [],
    "knowledge_ids": [],
    "qualifier": "",
    "attributes": {"국적/시대": "한국 - 고려", "재질": "도자기 - 청자"},
    "rooms": [{"gallery": "중·근세관", "room": "고려1"}],
    "e2e_selection_status": "unconfigured",
    "is_e2e_exhibit": null,
    "e2e_record_ids": []
  },
  "provenance": {
    "context_refs": [],
    "raw_text_hash": "ba3dda2761e7c1d0428d7fdf9e7e6cb5f477d032d04ecc643b3ca8776d83b8e8",
    "text_hash": "ba3dda2761e7c1d0428d7fdf9e7e6cb5f477d032d04ecc643b3ca8776d83b8e8",
    "preprocessing_status": "pending",
    "preprocess_version": null,
    "quality_flags": [],
    "indexable": null
  }
}
```

- 같은 전시품의 소장품 추가 설명은 `doc_id="exhibit:759_9256:collection_description"`인 별도 문서입니다. 그 문서의 `title`은 같은 전시품명이지만 `source_title`과 `source_url`은 소장품 페이지의 값이며, 두 설명은 각각의 문서 ID와 출처를 유지해 처리합니다.

### 배경 지식 문서 예시

다음도 실제 문서의 주요 필드입니다. 한국민족문화대백과사전 자료처럼 **출처명은 있지만 URL이 없는 경우도 정상 입력**입니다. 본문 속 통계·연대 등은 수집 당시 서술이므로 전처리 시점의 최신 사실로 자동 갱신하지 않습니다.

```json
{
  "schema_version": "gta-document-v1",
  "doc_id": "background:35b3ddafc40e78438ca89cc4c45babc388cb98b4339162149aff3ac878ddd9b4",
  "doc_type": "background",
  "title": "화장",
  "text": "화장(火葬)은 시신이나 유골을 불로 태워 장사를 지내는 방법이다. 힌두교의 장례 방법에서 유래하였으나, 한반도에는 불교와 함께 전파되었다. 불교의 영향력이 강했던 삼국시대와 고려시대에는 일부 왕이나 승려를 화장했다. 조선시대에는 유교와 조상 숭배 사상 때문에 국가가 화장을 엄하게 금지하였다. 일제강점기에는 국내에 들어온 일본인을 위해 화장이 다시 합법화되었고, 조선인들에게도 화장을 권장했으나 보편적 의례로 자리 잡지 못했다. 해방 후에도 화장률은 낮았으나 2000년대 들어 급증하였고, 2021년 현재 화장률은 90%를 넘어섰다.",
  "metadata": {
    "source": "한국민족문화대백과사전",
    "source_url": null,
    "source_title": null,
    "text_language": "ko",
    "source_language": null,
    "content_kind": "user_provided_text",
    "record_ids": ["760_26997"],
    "entity_ids": ["ec6c6c17774811bcb65c256439aa5dd26fc225524b2e2fcc7afee68c81164fc7"],
    "knowledge_ids": ["35b3ddafc40e78438ca89cc4c45babc388cb98b4339162149aff3ac878ddd9b4"],
    "qualifier": "",
    "attributes": {},
    "rooms": [{"gallery": "선사·고대관", "room": "백제"}],
    "e2e_selection_status": "unconfigured",
    "is_e2e_exhibit": null,
    "e2e_record_ids": []
  },
  "provenance": {
    "context_refs": [],
    "raw_text_hash": "47deba78f1fb6673701c8d10847e45f44ef25a636bf2ca95e4e926390c2cfcbb",
    "text_hash": "47deba78f1fb6673701c8d10847e45f44ef25a636bf2ca95e4e926390c2cfcbb",
    "preprocessing_status": "pending",
    "preprocess_version": null,
    "quality_flags": [],
    "indexable": null
  }
}
```

- Wikipedia·KHM 보완 자료는 `content_kind="source_based_korean_summary"`입니다. 영어·일본어 등의 원문을 참고했어도 `text_language="ko"`이며, 참고한 원문 언어는 `source_language`에 별도로 남습니다. 한국어 요약을 원문 전문이나 전체 번역으로 취급하지 않습니다.

## 3. Preprocessing: 정제와 품질 검토

전처리는 `text`를 다듬고 사용 가능한 근거인지 검토하는 단계입니다. 출처·ID·연결 정보는 유지합니다.

1. **입력 검증**: JSON 파싱, 스키마·필수 필드 타입, 고유 `doc_id`, 비어 있지 않은 본문, 포함된 출처 정보의 구조와 본문 해시를 확인한다. `documents.jsonl`의 행 번호와 오류를 기록하며 잘못된 행을 조용히 건너뛰지 않는다.
2. **문자 정리**: Unicode NFC, 줄바꿈, 앞뒤 공백과 불필요한 제어문자를 정리하되 문단 경계와 한자·괄호·단위·부정 및 추정 표현을 보존한다.
3. **확인된 노이즈 처리.**: HTML·UI 잔류물·복사된 각주 표기는 입력 본문의 패턴과 확인 가능한 출처를 검토한 뒤 제거한다. 판단이 불확실하면 검토 대상으로 남긴다. 예를 들어 `절본주12형태`, `관음보살주1은`에서 모든 숫자나 인접 단어를 함께 지우면 안 된다.
4. **내용 검토**: 동음이의어, 연대·인물 불일치, 오타 후보를 확인한다. 현재 사경 자료의 `1322년(공민왕 22)` 같은 충돌은 임의로 연도를 고치지 않고 검토 사유와 처리 결정을 남긴다.
5. **해시·상태 갱신**: 기존 `raw_text_hash`와 생성 이력의 해시는 유지하고, 정제한 `text`의 `text_hash`를 다시 계산한다. 실행 기록에는 입력 `documents.jsonl` 전체의 해시와 정제 규칙 버전·변경 내역·보류 이유를 남긴다.

현재 문서의 `preprocessing_status="pending"`, `indexable=null`은 아직 검토 전이라는 뜻입니다. **`quality_flags=[]`도 품질 검토를 통과했다는 뜻이 아닙니다.** 검토 후에는 다음처럼 구분합니다.

| 상태 | `preprocessing_status` | `indexable` | 이후 처리 |
| --- | --- | --- | --- |
| 아직 정제·검토 전 | `pending` | `null` | 전처리부터 진행 |
| 검토 결과 사용 가능 | `completed` | `true` | 청킹 대상 |
| 검토했으나 해결하지 못한 문제로 보류 | `completed` | `false` | 사유를 기록하고 청킹에서 제외 |

완료 문서에는 실제 `preprocess_version`을 넣습니다. `completed`와 `indexable=true`를 모두 만족하는 문서만 다음 단계로 넘깁니다. 보류 문서는 원본과 보고서에 남겨 나중에 수정·재처리할 수 있게 합니다. 정제 문서 사본을 저장한다면 보류 문서도 보존합니다.

현재 데이터에 적용할 기준은 다음과 같습니다.

- **출처 URL 누락은 허용**: 백과사전 90문서는 `source_url=null` 상태로 사용하며 출처명을 표시한다. 연관 전시품의 박물관 URL로 대체하지 않는다.
- **빈 속성도 허용**: 선정 전시품 47개는 `attributes={}`이지만 제목과 설명이 있다. 시대·재질을 추측해서 채우지 않는다.
- **출처별 본문을 유지**: 같은 `entity_id`나 URL만으로 합치지 않는다. 정확한 중복 병합을 도입한다면 모든 원본 ID와 전시품 연결을 보존한다.
- **배경 지식은 개념 설명으로 유지**: 연결된 전시품의 시대·재질을 배경 지식 자체의 속성으로 복사하지 않는다.
- **확인 방식도 보존**: KHM 한 건의 `source_access="search_index_text"`를 직접 본문 열람 완료로 바꾸지 않는다.

### E2E 시연 대상

92개는 수집 범위이고, 실제 시연은 약 20개를 별도로 선정합니다. 현재 270문서 모두 `e2e_selection_status="unconfigured"`다. 이때 `is_e2e_exhibit=null`과 `e2e_record_ids=[]`를 비대상 확정으로 해석해 제거하지 않는다.

팀에서 실제 시연 대상 전시품 ID를 확정하면 메타데이터를 갱신합니다. 대상 목록의 관리 방식은 팀에서 정하며, 선택 가능한 전시품 ID는 `doc_type="exhibit"`인 공통 문서의 `metadata.record_ids`에서 중복 없이 모읍니다. 확정 ID는 이 집합 안에 있어야 하며 중복·빈 목록을 허용하지 않습니다. 전시품 문서는 소속 여부를 boolean으로, 배경 문서는 `is_e2e_exhibit=null`을 유지하면서 `e2e_record_ids`에 연결 전시품과 확정 대상의 교집합을 넣습니다. 두 유형 모두 설정 상태는 `configured`로 바꿉니다. 시연과 직접 연결되지 않은 공통 배경 지식을 검색에서 제외할지는 별도의 검색 정책으로 정합니다.

## 4. Chunking: 문서별로 본문 나누기

짧은 문서는 한 청크로 유지하고, 긴 문서는 문단·절·문장 경계를 우선해 나눕니다. **서로 다른 문서를 한 청크에 합치지 않아야 합니다.** 같은 전시품이라도 상설전시 설명과 소장품 설명의 경계는 유지합니다.

먼저 임베딩 모델·토크나이저와 아래의 문맥 템플릿을 정합니다. 문자 수로 모델의 토큰 수를 대신하지 않습니다. 초기 비교 설정으로 `target_tokens=384`, `max_tokens=512`, `overlap_tokens=64`를 사용할 수 있으나, 이는 확정 최적값이 아닙니다. **512토큰 한도는 제목·문맥까지 포함한 최종 `embedding_text` 전체에 적용**하며 모델의 실제 입력 한도를 넘지 않아야 합니다.

문맥을 먼저 구성하고 남은 예산으로 본문을 나눈 뒤, 최종 문자열을 다시 토큰화합니다. 짧은 문서에는 overlap을 넣지 않고, 긴 문서는 문장 경계를 고려해 일부를 겹칩니다. 제목·문맥만으로 예산을 소진하면 선택 문맥을 줄이거나 설정을 수정하며, 본문을 조용히 잘라 버리지 않습니다.

청크에는 다음 정보를 담는 구성을 참고할 수 있습니다.

| 필드 | 의미 |
| --- | --- |
| `schema_version` | 제안 버전 `gta-chunk-v1` |
| `chunk_id`, `parent_doc_id`, `chunk_index` | 청크 고유 ID·원래 문서 ID·문서 안에서 0부터 시작하는 순번 |
| `doc_type`, `title`, `section_title` | 문서 종류·제목·절 제목. 절 제목이 없으면 `null` |
| `text` | 정제 본문에서 나눈 근거 구간 |
| `embedding_text` | 제목·확인된 문맥과 청크 본문을 합친 모델 입력 문자열 |
| `metadata`, `provenance` | 부모 문서에서 복사한 정보. 원본 참조와 출처를 청크 안에도 보존 |
| `text_hash`, `embedding_text_hash` | 청크 본문과 실제 임베딩 입력 각각의 SHA-256 |
| `embedding_token_count` | 실제 사용할 토크나이저로 측정한 최종 문자열의 토큰 수 |
| `chunking_version`, `embedding_template_version` | 청킹 규칙과 문맥 구성 규칙의 버전 |

`provenance.text_hash`는 **부모 문서 전체**의 해시이고, 청크 최상위 `text_hash`는 **해당 청크 본문**의 해시입니다. 둘을 혼동해 덮어쓰지 않아야 합니다.
`chunk_id`는 부모 ID·정제 본문 해시·청킹 설정/버전·순번·청크 본문 등으로 결정적으로 만들며 실행 시각이나 E2E 목록은 넣지 않습니다.

## 5. Embedding: 어떤 문자열을 벡터로 만들 것인가

**각 청크의 `embedding_text` 문자열 하나가 모델 입력 하나이고, 그에 대응하는 벡터 하나를 만듭니다.** 여러 청크를 배치로 보내도 청크별 대응은 유지합니다. 공통 문서나 청크의 JSON 객체 전체를 직렬화해 임베딩하지 않습니다.

전시품은 제목·확인된 시대/재질·설명 구분을 짧게 붙일 수 있습니다. 다음은 위 전시품 본문의 첫 문장을 사용한 **입력 구성 예시**이며, 실제로 이렇게 청킹을 실행했다는 뜻은 아닙니다.

```text
전시품: 청자로 만든 기와
국적/시대: 한국 - 고려
재질: 도자기 - 청자
설명 구분: 상설전시 설명

고려 시대에 건물 지을 때 사용한 청자 기와입니다.
```

배경 지식은 개념명·필요한 한정어와 본문을 사용합니다. 아래는 배경 문서 본문의 첫 문장을 사용한 같은 목적의 예시입니다.

```text
주제: 화장
설명 구분: 배경 지식

화장(火葬)은 시신이나 유골을 불로 태워 장사를 지내는 방법이다.
```

속성이 없으면 그 줄을 생략합니다. ID·URL·E2E 여부·수집 시각·검토 메모는 구조화 정보로 남기고 임베딩 문자열에는 넣지 않습니다. 확인되지 않은 문맥을 LLM으로 생성해 덧붙이는 단계는 기본 흐름에 포함하지 않습니다.

문맥에는 공통 문서의 `title`, `metadata.attributes.국적/시대`, `metadata.attributes.재질`처럼 이미 제공된 값을 사용합니다. `provenance.context_refs`에는 사용한 문서의 `doc_id`와 해당 필드 경로를 기록해 어떤 값으로 임베딩 입력을 만들었는지 추적합니다. 기존 출처 이력은 그대로 보존하고, 공통 문서에서 값을 사용했다는 사실을 넘어 특정 원문 페이지에서 직접 확인했다고 추정하지 않습니다.

모델의 식별자·버전·출력 차원·문서/질의 입력 규칙을 확정하고, 검색 질의에도 같은 모델과 그 모델이 요구하는 질의용 규칙을 적용합니다. 실패한 임베딩은 청크 ID와 함께 기록하며, 벡터 수·차원·청크와의 대응을 확인합니다. 모델 설정과 `embedding_text_hash`가 같으면 기존 벡터를 재사용할 수 있습니다. E2E 정보만 바뀌고 임베딩 문자열이 같으면 메타데이터만 갱신합니다.

## 6. 저장과 첫 검증

벡터와 본문·메타데이터는 같은 Qdrant point에 연결합니다. 벡터는 유사도 검색에 사용하고, payload에는 `chunk_id`, `parent_doc_id`, `text`, 제목, `metadata`, `provenance`를 보존합니다. 필요하면 `embedding_text`도 재현용으로 저장합니다. 검색 결과에서 LLM에 제공할 근거 본문과 사용자에게 표시할 출처명을 여기서 읽습니다.

동일한 모델·벡터 설정을 사용하는 전시품 청크와 배경 지식 청크는 같은 collection에 저장할 수 있습니다. 문서 종류별로 임베딩 과정을 분리할 필요는 없습니다. collection의 차원·거리 함수·필터용 필드는 팀에서 별도로 설정합니다. Qdrant point ID는 청크 ID에 대응하는 결정적 UUID 등으로 관리하고 원래 `chunk_id`를 payload에도 남깁니다.

첫 구현에서는 다음을 확인합니다.

1. 입력 270문서가 정제·보류·제외 결과에서 빠짐없이 설명되며, 전달받은 `documents.jsonl`과 ID·출처가 보존되는가.
2. `pending`이나 `indexable=null/false`인 문서가 청킹·임베딩으로 넘어가지 않는가.
3. 모든 청크에서 `parent_doc_id`를 통해 입력 `documents.jsonl`의 문서와 본문까지 추적할 수 있는가.
4. 모든 `embedding_text`가 모델·프로젝트 입력 한도 이내이고, 실패·누락된 벡터를 확인할 수 있는가.
5. E2E 질문 20~30개로 필요한 근거가 검색되는지, 동명이인·다른 유물의 설명이 섞이지 않는지 확인했는가.

처리 기록에는 입력 파일 해시·문서 수, 정제/청킹 버전과 설정, 변경·보류 이유, 청크 수·토큰 분포, E2E 설정 상태를 남기는 것이 좋습니다. 임베딩 모델·버전·차원과 성공/실패 내역도 재현 가능하게 기록하되, 기록 형식과 저장 방식은 팀에서 정합니다. 검색이 부족하면 지식 자체의 누락인지, 청킹·검색 문제인지, 검색된 근거를 이용하는 생성 문제인지 나누어 개선합니다.

## 7. 한국어 BM25 검색용 파생 표현

Qdrant 1.20의 BM25 인덱스는 기존 청크·Dense 벡터와 같은 point의 `bm25_text` 필드를 사용합니다.
이 필드는 제목과 검색용 본문을 공통 Kiwi 규칙으로 토큰화한 파생 데이터입니다. 원문 `text`,
Dense 입력 `embedding_text`, 기존 해시와 청크 ID는 바꾸지 않습니다. 토큰화 전 문자열은
`bm25_source_text`, 적용 규칙과 해시는 `bm25`에 별도로 보존합니다.

한글과 한자가 혼용된 자료는 원래 표현을 사용합니다. 한자가 있다는 이유만으로 번역하거나
삭제하지 않으며, `혜근惠勤`을 `혜근 혜근`처럼 중복 확장하지 않습니다. 한글이 전혀 없는 본문은
검토 대상으로 찾되, 실제 한국어 표현 적용은 문서 ID와 예상 원문 해시가 일치하는 승인 규칙에 한정합니다.

현재 승인된 검색용 표현은 다음 한 건입니다. (본문이 한자로만 구성되어 있습니다!)

| 항목 | 값 |
| --- | --- |
| 문서 | `exhibit:760_26990:collection_description` — 벼루 추가 설명 |
| 원문 | `脚 13本中 1本缺失. (脚數 13個中 1個缺)` |
| 한국어 검색용 본문 | `다리 13개 중 1개 결손. (다리 수 13개 중 1개 결손)` |
| 원문 SHA-256 | `839274b3edb191c32dabc6afa0d833f34405b998e5b8c815690bc9f058854f2d` |

[승인 규칙 파일](../apps/core/src/glance_core/rag/lexical_overrides.json)에 이 대응을 보관합니다.
원문이 변경되면 기존 번역을 자동 적용하지 않고 검토를 요구합니다. 승인되지 않은 한자-only 문서는
그대로 유지하고 색인 보고서에 남깁니다. 한자-only 판단은 한글 제목이 아닌 `text` 본문을 기준으로 합니다.

문서 적재와 질의에는 같은 Kiwi·모델 버전과 토큰화 규칙을 사용합니다. BM25를 위해 원천 문서를
바꾸거나 임베딩 API를 다시 호출할 필요는 없습니다. 영속 색인 구축·반복 적재·검증 절차는
[지식 색인 안내](../pipelines/knowledge-index/README.md#영속-bm25-색인)를 따릅니다.

BM25 입력 정보의 `status`는 적재 중 `building`이며, 전체 payload·벡터·정확한 point 개수를 검증한
후에만 `ready`가 됩니다. 부분 적재 상태를 완성된 검색 색인으로 사용하지 않습니다. 질의 토큰화는
공유 Kiwi processor에서 실행하고, 취소된 질의의 분석이 끝날 때까지 다음 worker 제출을 제한합니다.
