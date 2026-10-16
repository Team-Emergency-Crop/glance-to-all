# 파트별 개발 안내

- Web/Audio: apps/web의 capture·vad·playback, apps/core의 voice.
- System/Integration: apps/core의 api·orchestration·clients.
- Vision: apps/vision, pipelines/vision-index, pipelines/vision-training.
- RAG: apps/core의 rag, pipelines/knowledge-index.
- PM/Infra: scripts, infra, contracts, CI 구성·문서.

담당 앱의 pyproject/package.json에 의존성을 추가하고 잠금 파일도 갱신합니다.
계약 변경은 .proto 또는 이벤트 정본과 소비자 코드를 함께 수정합니다.
생성된 protobuf 코드를 직접 수정하거나 Core에서 Vision 패키지를 import하지 않습니다.
API 키·원본 이미지/영상·가중치·큰 색인은 Git에 넣지 않고 버전 manifest로 재현합니다.

초기 개발은 main에서 짧은 작업 브랜치를 만들고 작은 PR로 합치는 방식을 권합니다.
GitHub 저장소는 Team-Emergency-Crop/glance-to-all이며 origin은 해당 저장소를 가리킵니다.
CODEOWNERS의 실제 계정·GitHub 보호 설정은 아직 미등록입니다.
CI는 실제 파트별 검사 구성이 준비될 때 추가합니다.
