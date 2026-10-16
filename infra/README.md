# 인프라 연결 위치

현재 개발 실행은 scripts/dev.py가 담당합니다. Docker/Qdrant는 필수 실행 요소로 추가하지 않았습니다.
RAG 담당자가 Qdrant를 연결할 때 영속 볼륨·버전·백업/재색인 절차를 포함해 Compose를 추가합니다.
시연 장비가 정해지면 Web 정적 파일·API·WebSocket을 같은 HTTPS origin으로 제공하고
Core·Vision 접속 설정과 GPU 동작을 확인합니다. OS별 GPU 지원 확인 전 Vision 컨테이너화를 강제하지 않습니다.
