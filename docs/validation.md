# 최소 실행 검증

2026-10-16, macOS arm64, Python 3.11.17, uv 0.13.1, Node.js 24.18.0.

통과한 범위:

- bootstrap.py: 계약 생성 도구·Core·Vision 각각의 .venv 및 lock, Web 의존성 설치.
- Web: TypeScript 검사와 Vite production build.
- 실제 HTTP: Core health 200, Vision transport SERVING, AI readiness 503.
- 실제 WebSocket: 세션 생성, ping/pong, 미지원 발화 이벤트 오류, 연결 종료 후 세션 제거.
- 실제 Core → gRPC Vision 요청: 모델 미연결을 gRPC UNIMPLEMENTED / HTTP 501로 전달.
- Chrome Web 화면: 프록시를 통한 상태 확인, 세션 연결·pong·연결 종료.
- 전체 실행 스크립트 종료 후 세 서비스 포트 반환.

명령은 루트 README의 실행·확인 절을 따른다. 연결 검사는 scripts/smoke.py로 재현한다.

미검증/미구현: 실제 이미지 디코딩·검출·판별, STT/TTS/LLM/RAG, VAD·카메라·마이크·재생,
음성 끼어들기와 turn 취소, 모바일 브라우저·HTTPS/WSS, GPU/CUDA 성능·호환성.
따라서 이 결과는 AI 서비스 E2E 시나리오 통과를 의미하지 않는다.

Vision S0 휴대폰 카메라·자이로 실측과 S1 초기값은 [Vision S0 실측](vision-s0-measurement.md)에,
S1 품질 게이트 실기기 확인은 [Vision S1 확인](vision-s1-quality.md)에 기록한다.

Notion 문서는 수정 후 재로딩하여 반영을 확인했다. 기존 첨부 이미지는 원안 참고로 보존하고,
최신 실행 경계는 수정된 설명·서비스 Mermaid 도식으로 구분했다.

- [Notion 수정 화면](evidence/notion-updated-20261016.png)
- [Web 연결 확인 화면](evidence/web-smoke-20261016.png)
