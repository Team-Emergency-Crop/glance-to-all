# Detection 담당 연결 위치

백엔드 로컬 탐지·추적·ROI·작품 영역 추출을 구현합니다.
모델 버전·입력 크기·장비를 검증한 뒤 필요한 의존성을 apps/vision에 추가합니다.
fine-tuning은 pipelines/vision-training에서 수행하고 런타임과 실험 환경을 구분합니다.
