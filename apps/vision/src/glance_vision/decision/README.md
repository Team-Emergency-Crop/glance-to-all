# S6 작품 판정

S5 검색 결과(작품별 최고 유사도)로 `RecognitionOutcome`을 정하고, 작품 카탈로그의 RAG `record_id`를 `ArtworkRef.artwork_id`로 붙입니다.
기록은 [S6 문서](../../../../../docs/vision-s6-decision.md)에 있습니다.

| 조건 | 결과 |
| --- | --- |
| S3 타깃 없음 | `NO_ARTWORK` |
| 1위 유사도 < `low` | `UNKNOWN` (목록 밖 전시품) |
| 1위 ≥ `high` 그리고 1·2위 차이 ≥ `margin` | `RECOGNIZED`, 카탈로그 ID가 없으면 `UNKNOWN` |
| 그 외 | `UNCERTAIN` |

- 기준값은 [s6_decision.yaml](../../../config/s6_decision.yaml), 카탈로그는 [artworks.yaml](../../../config/artworks.yaml)에 있습니다.
- `selected`는 RECOGNIZED일 때만, `candidates`는 카탈로그 ID가 있는 작품만 넣습니다.
- 전체 흐름(S2→S3→S5→S6 → `RecognizeFrameResponse`)은 [pipeline.py](../pipeline.py)가 묶습니다.
