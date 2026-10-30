# 최소 실행 검증

## 2026-10-26 · 서버 첫 배포

Linux x86_64, Docker Engine 29.5.2, Compose 5.1.4, RTX 4080 SUPER 16GB에서 확인했습니다.

- [GitHub Actions 실제 CD](https://github.com/Team-Emergency-Crop/glance-to-all/actions/runs/40310278864) 성공. 배포 SHA는 `0fd8e7a911e35aeb63e856efa85ae7776b286e70`.
- Web/Core/Vision 모두 healthy. Web은 localhost에만 게시하고 기존 nginx를 통해 `https://gta.cspc.me`로 제공.
- 인증서 hostname/신뢰 검증과 갱신 timer/hook 확인. 인증서 만료일은 2027-01-24.
- 외부 HTTPS 경유 HTML 3개·VAD 자산 4개·HTTP·WebSocket ping/pong·Core→Vision gRPC·세션 정리 smoke 통과.
- 실제 브라우저에서도 Core 연결, Vision SERVING, WSS 세션 생성과 pong 확인.
- GPU 테스트 컨테이너의 `nvidia-smi`에서 RTX 4080 SUPER 조회 성공. 실제 CUDA 연산/모델 추론 검증은 아님.
- 같은 checkout의 캐시된 배포를 반복해 세 컨테이너가 재시작되지 않음을 확인. 기존 다른 서비스의 시작 시각도 유지.

`DEPLOY_ENABLED=true`로 설정했습니다. 이후 코드 변경은 main의 CI 성공 후 SSH로 배포합니다.
현재 Vision은 모델 미연결이며 인식 501·AI readiness 503은 의도된 상태입니다.
이 검증은 실제 인식·RAG·음성 API 통합이나 휴대폰 미디어 권한 검증을 포함하지 않습니다.

## 2026-10-26 · Compose와 CI 준비

macOS arm64, Docker Desktop / Engine 29.6.2, Compose 5.3.1에서 확인했습니다.

- Web/Core/Vision 이미지 빌드와 기본 Compose의 세 서비스 healthy.
- Caddy 경유 HTML 3개·VAD 자산 4개·HTTP·WebSocket ping/pong·Core→Vision gRPC·세션 정리.
- 개발용 Compose에서도 같은 smoke 통과. 실제 소스 변경으로 Vite 반영, Core reload, Vision Watch 재시작 확인 후 복원.
- 기존 Web 단위 테스트 48개·Core 단위 테스트 50개, TypeScript 검사·Web production build 통과.
- Vision import, protobuf 재생성 후 생성 코드 차이 없음, 두 Compose 설정과 배포 shell 구문 검사 통과.
- 브라우저에서 기본 Compose의 Core 연결·Vision SERVING·WebSocket 세션 생성과 pong 확인.
- 캐시된 빌드/실행을 반복해도 세 컨테이너의 시작 시각이 유지됨을 확인. 배포 빌드에는 `--provenance=false` 사용.

기본 실행은 CPU scaffold입니다. 인식 501·AI readiness 503은 의도된 상태이며 health와 구분합니다.
서버 SSH/CD·HTTPS 도메인·실제 GPU/모델·휴대폰 권한·실제 음성 API는 이번 검증 범위에 포함하지 않습니다.
GitHub CI는 GPU·외부 API 없이 기존 테스트/빌드·연결·계약·설정 검사만 수행하도록 구성했습니다.

## 2026-10-16 · 초기 scaffold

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
