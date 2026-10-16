# 현재 구조와 남은 결정

2026-10-16 기준. Web → HTTP/WebSocket → Core → gRPC → Vision.

Core: API·Orchestrator·Voice·RAG. 세션 상태는 Core 한 worker에만 둡니다.
Vision: 백엔드의 로컬 검출 → crop → 교체 가능한 작품 판별 구현.
작품 판별은 상용 멀티모달 API와 로컬 모델/검색 중 미정입니다.
VAD는 Web 클라이언트에 두고 즉시 재생 중단 후 서버 생성 취소를 전달할 계획입니다.

공통 artwork_id로 인식과 지식을 연결합니다. UNKNOWN의 자동 해설 LLM 호출은 막습니다.
상용 판별 API와 해설 생성 LLM은 서로 다른 역할입니다.
음성·RAG 스트리밍에는 session_id·turn_id·문맥 버전·청크 순서를 연결하고 오래된 결과를 폐기해야 합니다.

현재 구현은 연결 뼈대뿐입니다. 성공적인 인식·음성·RAG 결과를 만들어 내지 않습니다.
실제 검출 모델, 작품 판별 방식, DB·API, VAD, 프런트엔드 UI 프레임워크는 이후 담당자가 정합니다.
머신 OS·GPU·메모리 및 단일/복수 머신 배치도 미정입니다.

실제 서비스 연결 시:
1. Core 상태 전이를 중심으로 Web VAD·발화/재생 이벤트를 구현합니다.
2. Vision 검출·판별을 구현하고 실제 이미지로 UNKNOWN 거부·오인식을 확인합니다.
3. RAG 근거·LLM 스트림과 STT/TTS를 연결하고 실제 브라우저 재생으로 검증합니다.
4. HTTPS/WSS·모델/데이터 버전·시연 복구 절차를 고정합니다.
