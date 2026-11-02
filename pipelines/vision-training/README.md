# 검출 모델 학습 (Vision S2)

현장 촬영 자료로 `artifact` 단일 클래스 검출 모델을 fine-tune하는 작업 공간입니다.
학습 의존성(torch·ultralytics)은 런타임(`apps/vision`)과 분리하며, 원본·프레임·라벨·가중치는 Git 대신
GPU 서버의 `~/data`에 두고 재생성 경로와 해시만 [manifest](../../data/manifests/README.md)에 기록합니다.

## 환경

- 데이터 준비·테스트: Python 3.12, `uv sync` (macOS·Linux)
- 학습: Linux GPU 서버에서 `uv sync --group train` (torch CUDA 13.0 휠)

## 진행 순서

| 단계 | 명령 (이 폴더에서) | 산출물 (`~/data/s2`) |
| --- | --- | --- |
| 1. 목록 | `uv run python -m vision_training.inventory --raw ~/data/vision-raw --out ~/data/s2` | `inventory.csv` (해시·해상도·길이) |
| 2. 분할 | `uv run python -m vision_training.split --out ~/data/s2` | `split.csv` |
| 3. 프레임 추출 | `uv run python -m vision_training.extract --raw ~/data/vision-raw --out ~/data/s2` | `frames/<split>/<group>/*.jpg`, `frames.csv` |
| 4. 자동 라벨 초안 | `cd ~/data/models && uv run --project ~/work/vision-training python -m vision_training.autolabel --out ~/data/s2` | `labels_auto/`, `ls_tasks.json` |
| 5. 검수 프로젝트 | `uv run python -m vision_training.labelstudio setup --out ~/data/s2 --token-file <토큰 파일>` | Label Studio 프로젝트 |
| 5. 검수 결과 내보내기 | `uv run python -m vision_training.labelstudio export --out ~/data/s2 --token-file <토큰 파일>` | `labels/` (확정 라벨) |
| 5. 라벨 스냅샷 | `uv run python -m vision_training.labelstudio snapshot --name v1 --out ~/data/s2 --token-file <토큰 파일>` | `snapshots/v1/` (고정 라벨, manifest) |
| 6·7. 학습·평가 | `cd ~/data/models && uv run --project ~/work/vision-training python -m vision_training.train --out ~/data/s2 --snapshot v1 --model yolo26n.pt` | `runs/v1_yolo26n/`, `runs/summary.csv` |
| 8. ONNX | `cd ~/data/models && uv run --project ~/work/vision-training python -m vision_training.export --out ~/data/s2 --run v1_yolo26n` | `models/v1_yolo26n/artifact_det.onnx`, `manifest.json` (해시·입력 규격·PT/ONNX test 비교) |
| S5. 임베딩 비교 | `cd ~/data/models && uv run --project ~/work/vision-training python -m vision_training.embed eval --out ~/data/s2 --db ~/data/vision-db --snapshot v1_sample480 --det-run v1_sample480_yolo26n` | `~/data/vision-db/eval/result_*.json`, `museum_crops/` |
| S5. 임베딩 DB | `... embed export ... --model dinov2_vits14 --pool cls --sources api site` | `~/data/vision-db/models/<name>/embed.onnx`, `gallery.npy`, `gallery.json`, `manifest.json` |

- 스냅샷은 검수 도중 상태를 버전으로 고정합니다. test·val과 학습 설정(`s2_data.yaml`의 `train`)을 그대로 두고 버전마다 학습하면,
  train 라벨 양에 따른 성능 변화를 `runs/summary.csv`에서 비교할 수 있습니다.
- 결과 기록은 [Vision S2 작품 탐지 학습](../../docs/vision-s2-detection.md)에 있습니다.
- S5는 박물관 사진(`~/data/vision-db/museum/art_NN/`)과 S2 스냅샷 train 프레임으로 DINOv2 임베딩 DB를 만듭니다. 기록은 [Vision S4·S5](../../docs/vision-s5-embedding.md)에 있습니다.
- 평가는 mAP50·mAP50-95, 중앙 타깃 적중률(화면 중앙에 가장 가까운 예측 박스가 정답 중앙 박스와 IoU 0.5 이상),
  빈 장면 오탐률(빈 라벨 이미지에서 신뢰도 0.25 이상 박스를 낸 비율), GPU 추론 시간입니다.

- 원본 폴더 `작품N`은 임시 키 `art_NN`, `Trash 값`은 `trash`로 기록합니다. 실제 `artwork_id`는 RAG와 맞춘 뒤 연결합니다.
- 분할은 영상 파일 단위입니다. 그룹마다 이름순 마지막 영상을 test로 떼고, 나머지 영상의 끝 20%를 val로 씁니다(사이 2초 제외).
  모든 자료가 한 번의 방문에서 찍혀 test 점수는 실제보다 높게 나올 수 있습니다.
- 프레임은 실제 Vision 입력(S1 전송 960폭 JPEG q0.7)과 같은 크기·품질로 저장하고, 흐리거나 중복된 프레임은 뺍니다.
  초기값은 [s2_data.yaml](config/s2_data.yaml)에 있습니다.
- 자동 라벨은 YOLO-World(`train` 그룹, 가중치는 실행 폴더에 다운로드)로 만든 초안이며 학습에 바로 쓰지 않습니다.
  문구를 바꾸면 초안이 크게 달라집니다. 넓은 문구(`museum exhibit` 등)는 진열장·벽을 잡아 뺐습니다.

## 검수 (Label Studio)

Label Studio는 서버 `127.0.0.1:8091`에서만 띄우고(`label-studio start --internal-host 127.0.0.1 -p 8091`,
`LABEL_STUDIO_LOCAL_FILES_SERVING_ENABLED=true`, `LABEL_STUDIO_LOCAL_FILES_DOCUMENT_ROOT=~/data/s2`, API용 `--enable-legacy-api-token`),
Mac에서 `ssh -N -L 8091:localhost:8091 gta_train` 후 `http://localhost:8091`로 접속합니다. 이미지는 서버 밖으로 나가지 않습니다.

- 작업은 test → val → train 순서로 들어 있습니다. 평가 세트를 먼저 꼼꼼히 검수합니다.
- 초안 박스를 고치거나 지우고, 빠진 작품은 직접 그린 뒤 Submit합니다. 작품이 없는 장면은 박스 없이 Submit하면 빈 라벨이 됩니다.
- export는 Submit한 작업만 내보냅니다. 건너뛴 작업은 학습·평가에 쓰이지 않습니다.

## 라벨 기준

작품 하나(`artwork_id` 하나)에 박스 하나, 작품 본체만 감쌉니다.

- 그림은 액자를 포함하고 캡션 패널·벽은 제외합니다.
- 입체 작품은 보이는 본체 전체를 감쌉니다. 드리개처럼 작품의 일부인 장식은 포함하고 받침대·거치대·걸이는 제외합니다.
- 진열장 유리가 아니라 안의 작품에 박스를 칩니다. 여러 조각으로 된 한 작품은 전체를 박스 하나로 감쌉니다.
- 잘리거나 가려져도 알아볼 수 있으면 보이는 부분만 라벨하고, 포스터·모니터 속 작품 사진은 제외합니다.
- 화면의 주 작품은 항상 라벨합니다. 대상 17점이 아닌 다른 전시품은 960×540 프레임에서 짧은 변이 64px
  (화면 높이의 약 1/8) 이상일 때만 `artifact`로 라벨합니다. 어느 작품인지·목록 밖인지는 S6이 판정합니다.
- 배경 진열장 선반에 여러 점이 줄지어 놓인 전시품 무리는 크기와 관계없이 라벨하지 않습니다.
- 작품이 없는 장면(벽·안내판·관람객·빈 진열장)은 빈 라벨로 둡니다.

## 테스트

```
uv run python -m unittest discover -s tests
```
