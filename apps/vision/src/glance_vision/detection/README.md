# S2 작품 검출

학습한 YOLO ONNX(`artifact` 한 클래스)를 OpenCV DNN으로 CPU에서 실행합니다. 의존성은 기존 `opencv-python-headless`뿐입니다.
fine-tuning·ONNX 변환은 [vision-training](../../../../../pipelines/vision-training/README.md)에서 하고, 결과는 [S2 기록](../../../../../docs/vision-s2-detection.md)에 있습니다.

- 모델: 학습 서버 `~/data/s2/models/<run>/`의 `artifact_det.onnx`와 `manifest.json`을 저장소 루트 `data/artifacts/vision/detection/<run>/`에 복사합니다(Git 제외).
  경로는 [s2_detection.yaml](../../../config/s2_detection.yaml)에 있고, 불러올 때 manifest의 sha256으로 파일을 확인합니다.
  환경 변수 `VISION_DETECTION_MODEL`(ONNX 파일 경로)이 있으면 YAML 경로 대신 씁니다. 상대 경로는 `apps/vision` 기준입니다.
- `ArtifactDetector.detect(BGR)` → 신뢰도 순 `Detection`(입력 픽셀 좌표). 전처리·NMS는 학습 평가(ultralytics)와 같게 맞췄습니다.
- `closest_to_center`는 S2 평가의 중앙 타깃 정의입니다. 실제 타깃 선택은 [S3 targeting](../targeting/README.md)이 합니다.
- 아직 gRPC 파이프라인(`pipeline.py`)에는 연결하지 않았습니다. 확인은 S1 확인용 서버의 `/detect`(S2+S3)와 `/s1-lab.html`로 합니다.
