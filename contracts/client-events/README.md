# 최소 WebSocket 계약

연결: `/ws/session`. 현재 실제 구현된 메시지는 다음뿐입니다.

```json
{"type":"ping","request_id":"unique-request-id"}
```

서버 이벤트:
- 연결 시 `session.created`: session_id, mode=scaffold.
- ping 응답 `pong`: session_id, request_id.
- 지원하지 않는 이벤트: type=error, code=UNSUPPORTED_EVENT.

Core의 `api/events.py`가 현재 입력 검증 정본입니다. 새 이벤트를 구현할 때 JSON Schema와 예시를 함께 추가합니다.
VAD 발화 시작/종료·입력 음성·재생 큐·턴 취소 메시지는 아직 구현하지 않았습니다.
client_utterance_id는 Web, turn_id·작품 문맥 버전은 Core가 부여하는 방향을 유지합니다.
