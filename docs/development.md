# 파트별 개발 안내

- Glasses/Audio: [apps/glasses](../apps/glasses/)의 AIUI Agent와 탭·음성·재생 연동. [최종 설계와 구현 상태](architecture.md)를 기준으로 작업합니다.
- Web/Audio 실험: apps/web의 capture·vad·playback, apps/core의 기존 서버 STT/TTS 경로.
- System/Integration: apps/core의 api·orchestration·clients.
- Vision: apps/vision, pipelines/vision-index, pipelines/vision-training.
- RAG: apps/core의 rag, pipelines/knowledge-index.
- PM/Infra: scripts, infra, contracts, CI 구성·문서.

담당 앱의 pyproject/package.json에 의존성을 추가하고 잠금 파일도 갱신합니다.
계약 변경은 .proto 또는 이벤트 정본과 소비자 코드를 함께 수정합니다.
생성된 protobuf 코드를 직접 수정하거나 Core에서 Vision 패키지를 import하지 않습니다.
API 키·원본 이미지/영상·가중치·큰 색인은 Git에 넣지 않고 버전 manifest로 재현합니다.

협업 규칙은 [AGENTS.md](../AGENTS.md), 실행 예시는 [Git workflow](git-workflow.md)를 따릅니다.
최신 origin/main에서 작업 브랜치를 만들고 PR로 Squash merge합니다.
리뷰는 공통 영역·계약 변경 시 권장하며 필수 병합 조건으로 두지 않습니다.
GitHub 저장소는 Team-Emergency-Crop/glance-to-all이며 origin은 해당 저장소를 가리킵니다.
GitHub Free 비공개 저장소를 유지하며 필요한 협업 절차를 agent 지침으로 안내합니다.
CODEOWNERS·브랜치 보호·Rulesets를 전제로 하지 않습니다.
CI는 기존 단위 테스트·Web 빌드·Vision import·실제 전송 smoke·계약 생성 코드 일치·Compose 설정을 검사합니다.
문서 변경만 있으면 생략합니다. GPU/외부 API/컨테이너 빌드와 필수 리뷰·병합 보호 규칙은 추가하지 않습니다.
통합 실행은 루트 Compose, 수정 중 개발은 compose.dev.yaml을 함께 사용합니다. 자세한 명령은 루트 README를 따릅니다.
배포·nginx·서버 초기 설정은 인프라 담당자가 infra/에서 관리합니다.
포트·도메인·설정 템플릿은 버전 관리하고, 개인키·토큰·실제 환경 변수 파일은 커밋하지 않습니다.
