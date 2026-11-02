# S3 중앙 타깃 선택

S2 검출 결과(정지 프레임 1장)에서 화면 중앙의 물체 하나를 고르고 S5 임베딩에 넣을 정사각 크롭을 만듭니다.
프레임 사이 상태는 두지 않습니다. 작품 확정·해제는 Core `ArtworkTracker`가 합니다. 기록은 [S3 문서](../../../../../docs/vision-s3-targeting.md)에 있습니다.

- `select_target(detections, width, height, config)` → `TargetResult`
  - `target`: 점수(conf × 중심성 × 크기 가중치)가 가장 높은 후보. 기준(`min_score`) 미만이면 None → NO_ARTWORK
  - `crop_box`: 타깃 중심의 정사각 영역(화면 밖 포함 가능). `crop_square(image, crop_box, pad_value)`로 잘라 냅니다.
- 기준값은 [s3_targeting.yaml](../../../config/s3_targeting.yaml)에 있고 [s3_eval.py](../../../tools/s3_eval.py)로 비교합니다.
