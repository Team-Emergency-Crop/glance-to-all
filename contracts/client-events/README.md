# WebSocket 이벤트 계약

연결: `/ws/session`. 정본은 `apps/core/src/glance_core/api/events.py`이며, 이 문서는 그 요약이다.
새 이벤트는 정본에서 먼저 정하고 생산자·소비자를 함께 맞춘다. 별도 JSON Schema 파일은 아직 없다.

## Web → Core (JSON 텍스트, flat)

| type | 필드 | 상태 |
| --- | --- | --- |
| `ping` | `request_id` | 구현 |
| `speech_start` | `client_utterance_id?` | 구현. 진행 중인 턴을 취소(`barge_in`)하고 사용자 턴을 시작 |
| (binary) | 16kHz mono PCM16LE, 최대 15초 | 구현. `speech_start` 뒤 발화당 한 번 |
| `speech_end` | `byte_length`, `client_utterance_id?` | 구현. 받은 PCM과 길이를 대조 후 STT·RAG·TTS |
| `speech_misfire` | `client_utterance_id` | 구현. 같은 발화의 턴을 `misfire`로 취소 |
| `playback_end` | `turn_id` | 구현. 현재 자동 해설 턴이 끝까지 재생됐을 때만 `auto_done`에 반영 |
| `candidate_start` | `client_utterance_id`, `held_turn_id?` | **정의만, 미처리** |
| `candidate_end` | `client_utterance_id`, `byte_length` | **정의만, 미처리** |
| `candidate_cancel` | `client_utterance_id` | **정의만, 미처리** |

`candidate_*`는 해설 턴을 유지한 채 후보 발화를 판별하기 위한 입력이다(설계: `docs/audio-intent-handoff.md`).
형식은 검증되지만 Core는 아직 처리하지 않고 `error`(`UNSUPPORTED_EVENT`)로 거절하며 상태를 바꾸지 않는다.
후보 PCM은 `candidate_start` 뒤 기존과 같은 binary 프레임으로 보낼 예정이며, 처리 시점에 확정한다.

## Core → Web

연결 시 평문 이벤트(봉투 없음):

```json
{"type":"session.created","session_id":"...","mode":"scaffold"}
```

선택 필드 `capabilities`(예: `{"candidate_input": true}`)는 모델만 정의돼 있고 Core는 아직 보내지 않는다.
없으면 모든 선택 기능을 미지원으로 본다.

`ping` 응답 `pong`(평문): `session_id`, `request_id`.

그 밖의 서버 이벤트는 봉투 `{event_id, seq, session_id, type, ts, payload}`를 쓴다. `seq`는 세션 안에서 0부터 증가한다.

| type | payload | 상태 |
| --- | --- | --- |
| `turn_start` | `turn_id`, `trigger`(`user_speech`\|`auto_commentary`), `client_utterance_id?`, `artwork_id?` | 구현 |
| `transcript` | `turn_id`, `text`, `timings?` | 구현 |
| `turn_end` | `turn_id`, `total_chunks`, `timings?` | 구현. 서버 전송 완료이며 재생 완료가 아님 |
| `turn_cancel` | `turn_id`, `reason`(`barge_in`\|`misfire`\|`input_error`\|`artwork_changed`) | 구현 |
| `error` | `code`, `message`, `turn_id?`, `client_utterance_id?`, `retryable`, `stage?`, `artwork_id?`, `timings?` | 구현. 지원하지 않는 이벤트는 `UNSUPPORTED_EVENT` |
| `candidate_result` | `client_utterance_id`, `held_turn_id?`, `result`(`request`\|`ignore`\|`uncertain`\|`error`), `reason?`, `timings?` | **정의만, 미전송** |

음성은 별도 binary 프레임이다: `[4바이트 헤더 길이(빅엔디안)][UTF-8 JSON 헤더][WAV]`. 헤더에는 `session_id`, `turn_id`, `chunk_seq`, `mime_type`, `sample_rate_hz`, `sample_count`, `duration_ms`, `timings?`가 있다.

`client_utterance_id`는 Web, `turn_id`·작품 문맥 버전은 Core가 부여한다.
