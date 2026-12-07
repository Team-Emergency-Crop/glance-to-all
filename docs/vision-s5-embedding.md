# Vision S4·S5 크롭과 작품 임베딩

S3가 고른 타깃의 정사각 크롭을 DINOv2로 벡터화하고, 작품 DB와 코사인 유사도로 비교해 작품별 점수를 낸다.
DB를 만드는 일(Offline A)은 GPU 서버의 [embed.py](../pipelines/vision-training/src/vision_training/embed.py)가 하고,
런타임은 [embedding 모듈](../apps/vision/src/glance_vision/embedding/)이 OpenCV DNN으로 돌린다.
작품 판정(RECOGNIZED·UNCERTAIN·UNKNOWN 기준값)은 S6에서 정한다.

## S4: 이미 다른 단계에 있음

| 설계 S4 항목 | 위치 |
| --- | --- |
| 베스트 프레임 | 웹 S1이 정지할 때 3장 중 선명도 × 눈부심 점수가 가장 높은 1장을 보낸다. Vision은 1장만 받는다 |
| 크롭(여백·정사각 패딩) | S3 `crop_box`·`crop_square` ([S3 문서](vision-s3-targeting.md)) |
| 원근 보정 | 조건부 항목이라 1차에서 제외 |

## 흐름

```
[Offline A · GPU 서버]
 박물관 사진(작품별) → S2 모델로 작품 박스 → S3와 같은 정사각 크롭 ─┐
 현장 train 프레임 → 화면 중앙의 정답 박스 → 같은 크롭 ──────────────┤→ DINOv2 ViT-S/14 → CLS 벡터(384, L2 정규화)
                                                                      └→ gallery.npy + gallery.json(작품 키·출처·파일)
[런타임 · Mac]
 S3 크롭 → 224×224 → DINOv2 ONNX(OpenCV DNN) → 벡터 → DB와 내적 → 작품별 최고 유사도 상위 5개 → (S6 판정)
```

- 작품 키는 원본 폴더 `작품N`에서 온 임시 키 `art_NN`이다. RAG `artwork_id`가 정해지면 `gallery.json`의 키만 바꾼다.
- 작품 하나에 벡터가 여러 개 있고, 작품 점수는 그중 최고 유사도다. DB 696개(박물관 19 + 현장 677)를 numpy로 모두 비교한다(FAISS IndexFlatIP와 같은 계산).
- 쿼리와 DB 크롭 규칙(여백 0.12, 회색 114 패딩, 224 INTER_LINEAR 축소, ImageNet 정규화)이 같아야 한다. 두 코드가 같은 계산을 한다.

## 초기값 (시연 후 조정)

런타임 값은 [s5_embedding.yaml](../apps/vision/config/s5_embedding.yaml), DB 만들기 값은 [s5_embed.yaml](../pipelines/vision-training/config/s5_embed.yaml)에 있다.
DB 값을 바꾸면 서버에서 `embed export`를 다시 하고 폴더를 `data/artifacts/vision/embedding/`에 복사한다.

| 값 | 현재 | 의미 | 바꾸면 |
| --- | --- | --- | --- |
| 백본 (`--model`) | ViT-S/14 | DINOv2 크기. Mac 약 95 ms, 벡터 384차원 | ViT-B/14는 Mac에서 더 느리고(GPU 1.8 → 3.3 ms), 박물관 사진만 쓴 정답률은 오히려 낮았음(93.0% → 89.4%) |
| 풀링 (`--pool`) | cls | CLS 토큰 하나를 벡터로 씀 | `mean`(패치 평균)은 박물관 사진 DB 정답률 37%로 크게 떨어짐. `cls_mean`도 78%로 낮음(사진 수정 전 첫 평가) |
| DB 출처 (`--sources`) | api site | 박물관 사진 + 현장 train 프레임 | `aug`(증강)를 더하면 ViT-S 정답률이 떨어짐(박물관 사진 DB 93.0 → 88.3%). 현장 사진을 빼면 DB가 박물관 사진뿐이 됨 |
| `embed.input_size` | 224 | 크롭을 줄이는 크기(14 × 16 패치) | 키우면 작은 무늬를 더 보지만 처리 시간이 크기 제곱에 비례해 늘어남 |
| `museum.full_image` | 3장 | S2 박스가 작품 일부만 잡아 사진 전체를 쓰는 박물관 사진 | 사진을 바꾸면 `museum_crops/` 미리보기를 보고 다시 정함 |
| `museum.exclude` | 없음 | DB에서 뺄 사진(현장 작품과 다른 유물 등) | 처음 받은 작품6 사진이 다른 유물이라 뺐다가, 맞는 사진으로 바꾼 뒤 비움 |
| `museum.center_sigma` | 0.25 | 박물관 사진에서 작품 박스를 고르는 중심성 폭 | 사진은 작품이 크게 찍혀 S3(0.1)보다 넓게 둠 |
| `site.centered_max` | 0.2 | 현장 프레임 중 정답 박스가 중앙 0.2 이내인 것만 DB에 넣음 | S3 평가의 겨눈 프레임 기준과 같음 |
| `augment.*` | 장당 10개 | 박스 흔들기·원근·회전·밝기·색·블러·저해상도·눈부심·JPEG | 현재 DB에는 쓰지 않음. 강도를 낮춰 다시 비교할 수 있음 |
| `embedding.top_k` | 5 | 런타임이 돌려주는 상위 작품 수 | 판정에는 1·2위만 쓰고 나머지는 확인·로그용 |
| `crop.margin` · `pad_value` | 0.12 · 114 | S3와 같은 크롭 규칙 | S3 값과 함께 바꾸고 DB를 다시 만들어야 함 |

## 평가

쿼리는 test·val 프레임에서 겨눈 정답 박스(중앙 0.2 이내)를 자른 것이다(S3 평가와 같은 프레임).
art_NN은 1위 작품이 정답인지, trash(목록 밖 전시품 26장)는 1위 유사도가 얼마나 낮은지 본다.
현장 DB는 train 영상만 쓰고 test·val 영상은 쓰지 않았다.

### 백본·DB 비교 (test 754장, top-1)

| DB | ViT-S/14 cls | ViT-B/14 cls |
| --- | --- | --- |
| 박물관 사진만 (19장) | 93.0% | 89.4% |
| 박물관 사진 + 증강 (209장) | 88.3% | 89.3% |
| 현장 train 프레임만 (677장) | 100% | 100% |
| **박물관 사진 + 현장 (696장, 채택)** | **100%** (Mac 런타임) | — |

- val(394장)도 같은 경향이다. 박물관 사진만 쓰면 ViT-S 93.5%, ViT-B 90.3%이고, 현장 사진을 넣으면 100%다.
- S2 검출 박스로 자른 쿼리(det, S3 타깃이 정답 박스와 IoU 0.5 이상인 프레임)도 같다. test에서 박물관 사진 DB 94.2%, 현장 사진을 넣으면 100%다.
- 박물관 사진만 쓴 결과가 현장에 처음 가는 경우(현장 사진 없음)의 추정치다.
  현장 사진 DB의 100%는 같은 날 같은 조명에서 찍은 다른 영상이라 높게 나온다. 시연이 같은 전시실이면 이 조건에 가깝다.
- 처음 받은 작품6 사진은 다른 유물(舍羅 1286 조각)이어서 박물관 사진 DB 정답률이 0%였다. 맞는 사진으로 바꾼 뒤 100%다.
- 작품4는 박물관 사진과 현장 작품의 장식·뿔 길이가 조금 달라 보이지만 같은 유물이다(사용자 확인). 박물관 사진 DB 정답률 85.9%다.

### 박물관 사진 DB의 오답 (ViT-S, test)

| 오답 | 수 | 원인 |
| --- | --- | --- |
| 작품9·작품8 → 작품7 | 17 | 셋 다 흰 대리석 조각상(토르소·흉상) |
| 작품17·작품4 등 8점 → 작품1 | 33 | 작품1의 전시실 사진(어두운 배경·진열장)이 현장 사진과 비슷해 여러 쿼리를 끌어당김 |

### S6 기준값 참고 (채택 DB, test)

| | 1위 유사도 | 1·2위 차이 |
| --- | --- | --- |
| 맞힌 art_NN 754장 | p5 0.814, 중앙값 0.939 | p5 0.150, 중앙값 0.263 |
| trash 26장 (목록 밖) | 중앙값 0.515, p95 0.668, 최대 0.676 | 중앙값 0.036 |

맞힌 쿼리와 trash는 1위 유사도 0.68~0.81 사이에서 갈린다(AUROC 0.9999). 기준값은 S6에서 val로 정한다.
trash는 26장뿐이고 같은 날 찍은 장면이라, 시연 전에 다른 전시품 사진을 더 모아 확인해야 한다.

## 런타임 확인

| 항목 | 결과 |
| --- | --- |
| ONNX 변환 | PyTorch와 코사인 최소 0.999994 (DB 크롭 70장) |
| Mac 런타임 정답률 | 서버 평가와 같음 (test 754/754, val 383/383, 유사도 분포 소수 넷째 자리까지 같음) |
| Mac 처리 시간 | 임베딩 + 검색 중앙값 약 110 ms(p95 123 ms). 검출 포함 정지 프레임당 약 230 ms |
| 서버 CPU (onnxruntime) | 10~15 ms |

- 위치 임베딩(518 학습)을 224용으로 늘리는 bicubic 보간을 OpenCV DNN이 지원하지 않는다. 입력이 고정이라 내보낼 때 미리 계산한 값을 상수로 넣었다.
- 확인용 서버 `/detect`가 S3 타깃이 있으면 S5 검색 상위 5개(`matches`)와 `embed_ms`를 붙인다.
  [S1 정지 캡처 페이지](../apps/web/s1-lab.html)의 "S2·S3 켜기"에서 상위 3개 작품과 유사도를 보여 준다.
- 평가 도구: `uv run --directory apps/vision --locked python tools/s5_eval.py --images <images/test> --labels <labels/test> --cache <test_det.json>`

### 영상·사진 미리보기

[s5_preview.py](../apps/vision/tools/s5_preview.py)는 영상에서 일정 간격(기본 1초)으로, 사진은 장마다 S1 전송 규격(긴 변 960, JPEG q70)으로 바꿔
S2 → S3 → S5를 돌리고 결과를 그린 사진·모아 보기(`sheet.jpg`)·`summary.json`을 저장한다.

```
uv run --directory apps/vision --locked python tools/s5_preview.py "~/Downloads/Vision 촬영 자료/작품6/20261026_141438.mp4" \
    --out "~/Downloads/Vision 결과 자료/S5/preview" --every 2
```

- 분홍 박스 = S3 타깃, 왼쪽 아래 = S5에 들어간 크롭, 오른쪽 위 = 1위 작품의 DB 박물관 사진, 위쪽 = 상위 3개와 유사도·1·2위 차이(gap).
- 1위 글자 색(초록 ≥ 0.8, 노랑 0.7~0.8, 빨강 < 0.7)은 S6 전 확인용 임시 구분이다(`--high`·`--low`).
- 박물관 썸네일은 임베딩 폴더의 `museum_crops/`(서버 export 결과, Git 제외)에서 읽는다.
- S1 흔들림 판정은 거치지 않는다. 걷는 중의 흐린 프레임도 들어간다.
- DB에 들어간 train 영상은 당연히 맞게 나온다. 작품 폴더별 마지막 영상(test)과 `Trash 값`, 새로 찍은 영상으로 확인한다.

시험 결과 (2초·3초 간격):

| 입력 | 프레임 | 결과 |
| --- | --- | --- |
| 작품6 test 영상 | 19 | art_06 18장(유사도 0.82~0.98), NO_ARTWORK 1장(걷는 중 흐리고 중앙에서 벗어난 프레임) |
| Trash 영상 3개 + 사진 5장 | 55 | NO_ARTWORK 47장, 타깃 8장의 1위 유사도 0.41~0.73 |

- Trash 중 하나(목록 밖 큰 항아리)는 1위 art_02 0.727로 test trash 최대값(0.676)보다 높았지만, 2위 art_15 0.725와 차이가 0.002였다.
  S6에서 유사도 기준만으로는 부족하고 1·2위 차이(margin) 기준을 함께 써야 한다는 근거다.

### 폰 확인 (2026-11-02)

Galaxy S21, 모니터에 띄운 작품 사진을 S1 정지 캡처로 9건 찍었다. 원본 기록 JSON은 로컬에만 둔다.

| 캡처 | 비춘 것 | 결과 | 1위 · 2위 (유사도) |
| --- | --- | --- | --- |
| #4 | 작품7 | 맞음 | art_07 0.94 · art_08 0.72 |
| #5~#7 | 작품4 | 맞음 (3건) | art_04 0.92~0.93 · art_06 0.56~0.58 |
| #8 | 작품 없음 | NO_ARTWORK (맞음) | 화면 위쪽 (0.46, 0.25)에 검출 conf 0.92가 있었지만 중심성 0.03으로 걸러짐 |
| #9 | 작품11 | 맞음 | art_11 0.81 · art_04 0.44 (흐린 캡처, 선명도 869) |
| #10~#12 | 작품16 | 맞음 (3건) | art_16 0.86~0.87 · art_08 0.65~0.66 (밝은 영역 12%) |

- 7/7 맞았고 1위 유사도 0.81~0.94, 1·2위 차이 0.20~0.37로 test 분포와 비슷하다.
- 처리 시간(Mac): 검출 약 122 ms + 임베딩 약 93 ms = 약 215 ms. 첫 호출은 529 ms.
- 모니터 화면이라 실제 전시실의 조명·반사·유리와 다르다. 현장 확인이 남아 있다.

## 실행 (GPU 서버)

```
# 박물관 사진: ~/data/vision-db/museum/art_NN/*.jpg
cd ~/data/models && uv run --project ~/work/vision-training python -m vision_training.embed eval \
    --out ~/data/s2 --db ~/data/vision-db --snapshot v1_sample480 --det-run v1_sample480_yolo26n
cd ~/data/models && uv run --project ~/work/vision-training python -m vision_training.embed export \
    --out ~/data/s2 --db ~/data/vision-db --snapshot v1_sample480 --det-run v1_sample480_yolo26n \
    --model dinov2_vits14 --pool cls --sources api site
# Mac으로 복사 (Git 제외, museum_crops/는 s5_preview.py 썸네일용)
rsync -a gta_train:~/data/vision-db/models/dinov2_vits14_cls_api-site/ \
    data/artifacts/vision/embedding/dinov2_vits14_cls_api-site/
```

DINOv2 코드·가중치는 PyTorch Hub(facebookresearch/dinov2)에서 서버 `~/.cache/torch/hub`로 받는다.

## 산출물

| 파일 | 위치 |
| --- | --- |
| `embed.onnx` (87 MB) | sha256 `eba9009038f10eff0a77db5c6ccc3cbcda01e8fd8913e2ba7938c223cf846e36` |
| `gallery.npy` (696 × 384) | sha256 `d316d8bf29af7c4e0189bc5cc9448dc75fa7a20631734943b29430da9f8e95a7` (2026-11-02 작품6 사진 교체 후) |
| `gallery.json`, `manifest.json` | 행별 작품 키·출처·파일, 입력 규격·크롭 규칙·변환 비교 |

서버 `~/data/vision-db/models/dinov2_vits14_cls_api-site/`(이전 DB는 `.prev`), Mac `data/artifacts/vision/embedding/dinov2_vits14_cls_api-site/`에 있다.
박물관 사진은 서버 `~/data/vision-db/museum/`과 Mac `~/Documents/박물관사진/`에만 둔다.

## 한계

- 현장 사진 DB는 한 번의 방문에서 찍은 자료라 test 100%는 실제보다 높을 수 있다. 다른 날·조명에서 다시 확인해야 한다.
- 목록 밖 전시품(trash) 쿼리가 26장뿐이다.
- 증강은 이번 설정에서 효과가 없었다. 원인(강도·DB 쏠림)은 확인하지 않았다.
- [gRPC 파이프라인](../apps/vision/src/glance_vision/pipeline.py)에 S2 검출 → S3 타깃 → S5 임베딩 검색 → S6 판정을 연결했다. 모델·갤러리 파일은 실행 환경에서 별도로 준비한다.
