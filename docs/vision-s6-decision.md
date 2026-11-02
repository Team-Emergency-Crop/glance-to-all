# Vision S6 작품 판정과 Core 연결

S5 검색 결과로 RECOGNIZED·UNCERTAIN·UNKNOWN·NO_ARTWORK를 정하고, 작품 카탈로그의 RAG `record_id`를 붙여
gRPC `RecognizeFrame` 응답으로 Core에 보낸다. 코드는 [decision 모듈](../apps/vision/src/glance_vision/decision/)과
[pipeline.py](../apps/vision/src/glance_vision/pipeline.py), 기준값은 [s6_decision.yaml](../apps/vision/config/s6_decision.yaml),
카탈로그는 [artworks.yaml](../apps/vision/config/artworks.yaml)이다.

## 흐름

```
웹: 정지(STILL) 캡처 1장 → Core POST /api/sessions/{id}/frames
Core → Vision: RecognizeFrame(session_id, request_id, frame_seq, JPEG)
Vision: S2 검출 → S3 중앙 타깃·크롭 → S5 임베딩 검색(작품별 최고 유사도) → S6 판정 → 카탈로그 ID
Vision → Core: outcome, selected_artwork(RECOGNIZED만), candidates(상위 3개), model_version, metadata·frame_seq 그대로
Core: ArtworkTracker가 RECOGNIZED 연속(confirm_frames)으로 작품 확정 → RAG TurnContext
```

| 조건 | outcome | Core에서 |
| --- | --- | --- |
| S3 타깃 없음 | NO_ARTWORK | 연속(clear_frames)이면 현재 작품 해제 |
| 1위 유사도 < low | UNKNOWN | 목록 밖 전시품. 해설하지 않음 |
| 1위 ≥ high 그리고 1·2위 차이 ≥ margin | RECOGNIZED | `selected_artwork.artwork_id` = RAG `record_id`, `title` = RAG 제목 |
| 위와 같지만 카탈로그 ID 없음 | UNKNOWN | 해설할 ID가 없음. 현재 17점 모두 ID가 있어 해당 없음 |
| 그 외 | UNCERTAIN | 현재 작품·후보 연속을 건드리지 않음 |

- `candidates`는 카탈로그 ID가 있는 작품만 유사도 순으로 3개 넣는다. 유사도는 보정된 확률이 아니다.
- Vision 로그에 프레임마다 판정·이유·1위 작품 키·유사도·차이·처리 시간을 남긴다(이미지는 남기지 않음).
- 모델 파일이 없으면 서버는 인식 없이 뜨고 `RecognizeFrame`은 UNIMPLEMENTED(Core HTTP 501)로 응답한다.
  모델을 불러오면 health `glance.v1.VisionService`가 SERVING이 된다.

## 초기값 (시연 후 조정)

| 값 | 현재 | 의미 | 바꾸면 |
| --- | --- | --- | --- |
| `decision.high` | 0.8 | 1위 유사도가 이 값 이상이어야 RECOGNIZED | 내리면 확정이 늘지만 비슷한 목록 밖 유물을 잘못 확정할 수 있음(val 0.76·차이 0.06: 양성 100%, 작품 하나 빼기 음성 4/383 잘못 확정) |
| `decision.margin` | 0.1 | 1위와 2위 유사도 차이가 이 값 이상이어야 RECOGNIZED | 줄이면 비슷한 두 작품 사이에서 확정이 늘고, 늘리면 UNCERTAIN이 늘어남. 목록 밖 항아리(1위 0.727, 차이 0.002) 같은 경우를 막는 값 |
| `decision.low` | 0.7 | 1위 유사도가 이 값 미만이면 UNKNOWN(목록 밖) | 올리면 애매한 양성도 UNKNOWN으로 감(0.75에서 val 양성 2장). UNKNOWN과 UNCERTAIN은 둘 다 해설하지 않으므로 확정에는 영향 없음 |
| `decision.candidates` | 3 | 응답 candidates 수 | Core·화면 표시용. 판정에는 영향 없음 |
| `decision.embedding_model` | dinov2_vits14_cls_api-site | 이 기준값을 정한 임베딩 모델 | 다른 모델이 로드되면 경고. 모델을 바꾸면 기준값을 다시 정함 |
| `artworks.yaml` | 17/17 ID (2026-11-02 확정) | Vision 임시 키 → RAG `record_id`·제목 | 작품을 추가하면 임베딩 DB와 이 표를 함께 갱신. ID를 비우면 그 작품은 UNKNOWN으로 나감 |

## 작품 카탈로그 (2026-11-02 확정)

[artworks.yaml](../apps/vision/config/artworks.yaml)의 Vision 임시 키와 RAG `record_id`(= `ArtworkRef.artwork_id`) 대응이다.

| 키 | record_id | 제목 | 키 | record_id | 제목 |
| --- | --- | --- | --- | --- | --- |
| art_01 | `760_85` | 금관과 금허리띠 | art_10 | `760_50000` | (RAG 자료에 없음) |
| art_02 | `760_27001` | 뿔잔 | art_11 | `759_29428` | 번개무늬가 있는 청자 배모양 그릇 |
| art_03 | `760_27002` | 뚜껑 있는 굽다리 접시 | art_12 | `759_29677` | 청자 투각 칠보무늬 향로 |
| art_04 | `760_27003` | 사슴장식 구멍 단지 | art_13 | `759_27635` | 청자 기린모양 향로 |
| art_05 | `760_27092` | [촉각전시물] 백제금동대향로 | art_14 | `760_50001` | (RAG 자료에 없음) |
| art_06 | `760_29938` | 새모양 토기 | art_15 | `759_17011` | 청녕사년명 동종 |
| art_07 | `756_29590` | [촉각전시물] 가이우스 율리우스 카이사르의 초상 | art_16 | `759_29429` | 앉아있는 모습의 보살상菩薩像 |
| art_08 | `756_27555` | 아테나/미네르바 | art_17 | `759_29229` | 새로운 선풍禪風을 일으킨 선각왕사禪覺王師 혜근惠勤 |
| art_09 | `756_27554` | 베누스상 | | | |

- 작품7은 현장에서 찍은 재현품(촉각전시물)이다. 원본은 `756_27560`이다.
- 작품13·15·17 등 11점은 RAG 시나리오 문서([rag-scenario-test.md](rag-scenario-test.md))의 `record_id`와 같다.

## 기준값 정하기 (Offline B, val)

[s6_eval.py](../apps/vision/tools/s6_eval.py)가 Mac 런타임으로 쿼리 벡터를 만들고 조합을 비교한다.

| 쿼리 | 수 | 만드는 법 |
| --- | --- | --- |
| 양성 gt | 383 | 겨눈 art_NN 프레임의 정답 박스 크롭 |
| 양성 det | 383 | S2 검출 → S3 타깃 크롭(정답과 IoU 0.5 이상) |
| 작품 하나 빼기 | 383 | 양성 gt에서 정답 작품을 DB에서 뺀 것처럼 계산(목록과 비슷하지만 없는 유물) |
| trash | 25 | 목록 밖 전시품 프레임의 정답 박스·S3 타깃 크롭 |

| 분포 (val) | 1위 유사도 p5 / 중앙값 / 최대 | 1·2위 차이 p5 / 중앙값 / p95 |
| --- | --- | --- |
| 양성 det | 0.835 / 0.913 / 0.981 | 0.141 / 0.238 / 0.446 |
| 작품 하나 빼기 | 0.447 / 0.673 / 0.802 | 0.002 / 0.027 / 0.081 |
| trash | 0.490 / 0.560 / 0.692 | 0.026 / 0.092 / 0.210 |

| high · margin · low | 양성 det RECOGNIZED | 양성 gt | 음성 잘못 확정 (빼기 + trash) |
| --- | --- | --- | --- |
| 0.76 · 0.06 · 0.75 (그리드 최적) | 383/383 | 380/383 | 4/408 |
| 0.78 · 0.1 · 0.7 | 377/383 | 374/383 | 0/408 |
| **0.8 · 0.1 · 0.7 (채택)** | **373/383 (97.4%)** | 372/383 | **0/408** |
| 0.82 · 0.1 · 0.7 | 372/383 | 370/383 | 0/408 |

- 양성을 다른 작품으로 확정한 경우는 모든 조합에서 0이다. 놓친 양성은 UNCERTAIN이 되고, 다음 정지 캡처에서 다시 판정된다.
- 그리드 최적값은 val 양성이 같은 날 찍은 쉬운 자료라 경계에 붙는다. 여유를 두고 0.8·0.1을 택했다.

### test 확인 (채택값 0.8 · 0.1 · 0.7)

| 쿼리 | 수 | RECOGNIZED | UNCERTAIN | UNKNOWN |
| --- | --- | --- | --- | --- |
| 양성 det | 752 | 719 정답 (95.6%) · 오답 0 | 30 | 3 |
| 양성 gt | 754 | 713 정답 (94.6%) · 오답 0 | 38 | 3 |
| 작품 하나 빼기 | 754 | **2 (0.27%)** | 243 | 509 |
| trash | 122 | 0 | 0 | 122 |

- 음성 잘못 확정은 876개 중 2개(0.23%)로 목표(1%) 안이다. 양성을 다른 작품으로 확정한 경우는 없다.
- test 양성 1위 유사도 p1은 0.74, 작품 하나 빼기 최대는 0.83으로 val(0.78, 0.80)보다 겹침이 조금 크다.
- 놓친 양성 33장은 대부분 UNCERTAIN이다. 웹이 정지할 때마다 다시 보내므로 다음 캡처에서 확정될 수 있다.

## Core 연결 확인

Mac에서 Vision gRPC(모델 로드)와 Core(uvicorn)를 띄우고, WebSocket 세션을 연 뒤 Core `POST /api/sessions/{id}/frames`로 test 프레임을 보냈다(2026-11-02).

| 보낸 프레임 | Core가 받은 응답 |
| --- | --- |
| 작품16 × 3장 | RECOGNIZED, `759_29429` "앉아있는 모습의 보살상菩薩像" (유사도 0.94, 차이 0.17~0.24) → Core가 3연속으로 확정할 조건 |
| 작품10 | UNKNOWN (`no_catalog_id`, 1위 art_10 0.90). 당시 대응표에 ID가 없었음. 지금은 `760_50000`으로 RECOGNIZED |
| trash | NO_ARTWORK (검출 없음) |
| 작품 없는 프레임 | NO_ARTWORK (S3 타깃 없음) |

- 응답의 `metadata`(session_id·request_id)와 `frame_seq`가 요청과 같고, `model_version`은 `v1_sample480_yolo26n+dinov2_vits14_cls_api-site`이다.
- health: transport와 `glance.v1.VisionService` 모두 SERVING. Core `/api/vision/status`의 `recognition_ready`는 Core 쪽 고정값(false)이라 그대로다.
- 처리 시간: 평소 Mac에서 프레임당 약 0.2초. 이 확인은 다른 계산과 동시에 돌려 0.4~1.4초였다.
  Core 기본 gRPC 제한 시간은 2초(`VISION_TIMEOUT_SECONDS`)라 Mac이 바쁘면 넘을 수 있다.
- 실행 (저장소 루트, 터미널 두 개):
  ```
  uv run --directory apps/vision --locked python -m glance_vision.grpc_server
  uv run --directory apps/core --locked uvicorn glance_core.main:app --host 127.0.0.1 --port 8000 --workers 1
  ```

## 한계

- 양성·음성 모두 한 번의 방문에서 찍은 자료다. 목록 밖 음성(trash)이 적어 작품 하나 빼기로 보완했다.
- Core `ArtworkTracker`는 RECOGNIZED 3번 연속으로 확정하는데 웹은 정지할 때마다 1장을 보낸다(S3 문서 "Core와 맞출 점").
- 작품10(`760_50000`)·14(`760_50001`)는 RAG 수집 자료(exhibits*.jsonl)에 없는 ID라 제목(`title`)을 비워 보낸다.
- Docker 이미지에는 모델을 넣지 않는다. 컨테이너에서 인식하려면 `data/artifacts/vision`을 `/app/data/artifacts/vision`에 마운트해야 한다(Compose 설정은 바꾸지 않음).
