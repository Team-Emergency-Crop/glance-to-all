# S5 작품 임베딩·검색

S3 정사각 크롭을 DINOv2 ViT-S/14 ONNX(OpenCV DNN, CPU)로 384차원 벡터로 만들고, 작품 DB와 코사인 유사도로 비교합니다.
DB 만들기·ONNX 변환은 [vision-training embed.py](../../../../../pipelines/vision-training/src/vision_training/embed.py)에서 하고, 결과는 [S5 문서](../../../../../docs/vision-s5-embedding.md)에 있습니다.

- 모델·DB: 학습 서버 `~/data/vision-db/models/<name>/`의 `embed.onnx`·`gallery.npy`·`gallery.json`·`manifest.json`을
  저장소 루트 `data/artifacts/vision/embedding/<name>/`에 복사합니다(Git 제외). 경로는 [s5_embedding.yaml](../../../config/s5_embedding.yaml)에 있고, 불러올 때 sha256으로 확인합니다.
  환경 변수 `VISION_EMBEDDING_MODEL_DIR`(폴더 경로)이 있으면 YAML 경로 대신 씁니다. 상대 경로는 `apps/vision` 기준입니다.
- `ArtworkEmbedder.search(crop)` → 작품별 최고 유사도 상위 `top_k`개 `Match(artwork_key, score)`. `embed(crop)`은 벡터만 돌려줍니다.
- `artwork_key`는 임시 키 `art_NN`입니다. 판정(RECOGNIZED·UNCERTAIN·UNKNOWN)은 S6에서 정합니다.
- 아직 gRPC 파이프라인(`pipeline.py`)에는 연결하지 않았습니다. 확인은 S1 확인용 서버의 `/detect`(S2+S3+S5)로 합니다.
