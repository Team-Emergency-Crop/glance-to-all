# WebSocket 이벤트 계약

연결: `/ws/session`. 정본은 `apps/core/src/glance_core/api/events.py`이며, 이 문서는 그 요약이다.
새 이벤트는 정본에서 먼저 정하고 생산자·소비자를 함께 맞춘다. 별도 JSON Schema 파일은 아직 없다.

참가자용 `/docent` 페이지는 `GET /api/docent/artworks`의 `introduction`을 선택한 작품 제목 아래에 표시하고
`/ws/docent/{artwork_id}`에 연결한다. 서버의 `ready` 수신 후 클라이언트가 질문을 평문 텍스트로 보내면
`text` 이벤트의 `text` 필드에 새 답변 조각이 오고 `done`으로 끝난다. 실패는 `error`와 관람객용 문구,
진행 중 중복 요청은 `busy`로 알린다. 서버는 연결마다 해당 작품의 사전 해설을 첫 assistant 이력으로 넣는다.
탭은 방문한 작품별 연결을 재사용한다. 전체 초기화나 페이지 종료 시 모든 연결을 닫고 진행 중인 생성을 취소한다.
재연결하면 그 작품의 해설만 있는 새 이력에서 시작한다.
이 텍스트 경로의 정의는 [참가자 채팅 API](../../apps/core/src/glance_core/api/docent.py)에 있다.

## Web → Core (JSON 텍스트, flat)

| type | 필드 | 상태 |
| --- | --- | --- |
| `ping` | `request_id` | 구현 |
| `speech_start` | `client_utterance_id?` | 구현. 진행 중인 턴을 취소(`barge_in`)하고 사용자 턴을 시작 |
| (binary) | 16kHz mono PCM16LE, 최대 15초 | 구현. `speech_start` 뒤 발화당 한 번 |
| `speech_end` | `byte_length`, `client_utterance_id?` | 구현. 받은 PCM과 길이를 대조 후 STT·RAG·TTS |
| `question_text` | `client_utterance_id`, `text` | 구현. 같은 ID의 열린 `speech_start`에 최종 전사를 한 번 제출. Core STT 없이 RAG·기존 TTS |
| `speech_misfire` | `client_utterance_id` | 구현. 같은 발화의 턴을 `misfire`로 취소 |
| `playback_end` | `turn_id` | 구현. 현재 자동 해설 턴이 끝까지 재생됐을 때만 `auto_done`에 반영 |
| `playback_abort` | `turn_id`, `outcome`(`stopped`\|`error`), `reason?` | 구현. 사용자가 중단하거나 재생이 실패한 턴 정리 |
| `candidate_start` | `client_utterance_id`, `held_turn_id?` | `capabilities.candidate_input === true`일 때 구현 |
| `candidate_end` | `client_utterance_id`, `byte_length` | 후보 PCM 길이 대조 후 의도 판정 |
| `candidate_cancel` | `client_utterance_id` | 해당 후보를 폐기 |
| `candidate_draft` | `client_utterance_id`, `byte_length` | `capabilities.early_stt === true`일 때 후보 STT 미리 시작 |
| `client_metrics` | `turn_id?`, `client_utterance_id?`, `input_mode`, `status`, `reason?`, `timings`, `counts?` | `capabilities.client_metrics === true`일 때 턴 측정이 끝나면 한 번. 턴 기록 DB에만 남기고 응답 없음 |

`client_metrics.timings`는 클라이언트 시계로 잰 구간(ms, 키 16개 이하)이며 서버 시각과 빼지 않는다.
턴 기록 화면·JSONL은 같은 `session_id`·`turn_id`의 서버 `timings` 옆에 `client_metrics`로 보여 준다.

`candidate_*`는 해설 턴을 유지한 채 후보 발화를 판별하기 위한 입력이다(설계: `docs/audio-intent-handoff.md`).
후보 PCM은 `candidate_start` 뒤 binary 프레임으로 보내며, `candidate_end`로 전체 길이를 알린다.
자세한 동작과 설정은 [오디오–Core 연동](../../docs/audio-core-handoff.md)의 후보 발화 계약을 따른다.

## Core → Web

연결 시 평문 이벤트(봉투 없음):

```json
{"type":"session.created","session_id":"...","mode":"scaffold","capabilities":{"text_input":true,"candidate_input":true}}
```

`session.created.capabilities.text_input === true`일 때 `question_text`를 사용한다. 없으면 미지원이다.
현재 서버는 `text_input: true`, `client_metrics: true`와 후보 입력 지원 여부를 알린다. 기존 PCM/WAV 계약은 유지한다.

`question_text.text`는 앞뒤 공백 제거 후 1~1,000자이고, 전체 이벤트는 UTF-8 4KiB 이하다.
한 발화에 PCM과 텍스트를 섞으면 `INPUT_MODE_MISMATCH`로 해당 입력을 정리한다.
현재 발화와 다른 ID의 늦은 텍스트와 이미 제출한 동일 발화의 재전송은 재실행하지 않는다.
빈 인식 결과·취소는 텍스트를 보내지 않고 `speech_misfire`로 닫는다.
텍스트 입력도 TTS를 위해 Core Voice 설정이 필요하며, `stt_ms`를 0으로 만들지 않고 생략한다.

`ping` 응답 `pong`(평문): `session_id`, `request_id`.

그 밖의 서버 이벤트는 봉투 `{event_id, seq, session_id, type, ts, payload}`를 쓴다. `seq`는 세션 안에서 0부터 증가한다.

| type | payload | 상태 |
| --- | --- | --- |
| `turn_start` | `turn_id`, `trigger`(`user_speech`\|`auto_commentary`), `client_utterance_id?`, `artwork_id?` | 구현 |
| `transcript` | `turn_id`, `text`, `timings?` | 구현 |
| `turn_end` | `turn_id`, `total_chunks`, `timings?` | 구현. 서버 전송 완료이며 재생 완료가 아님 |
| `turn_cancel` | `turn_id`, `reason`(`barge_in`\|`misfire`\|`input_error`\|`artwork_changed`) | 구현 |
| `error` | `code`, `message`, `turn_id?`, `client_utterance_id?`, `retryable`, `stage?`, `artwork_id?`, `timings?` | 구현. 지원하지 않는 이벤트는 `UNSUPPORTED_EVENT` |
| `candidate_result` | `client_utterance_id`, `held_turn_id?`, `result`(`request`\|`ignore`\|`uncertain`\|`error`), `reason?`, `timings?` | 후보 판정 완료 시 전송 |

음성은 별도 binary 프레임이다: `[4바이트 헤더 길이(빅엔디안)][UTF-8 JSON 헤더][WAV]`. 헤더에는 `session_id`, `turn_id`, `chunk_seq`, `mime_type`, `sample_rate_hz`, `sample_count`, `duration_ms`, `text?`, `timings?`가 있다.
`text`는 그 청크가 읽는 구절(자막용, 앞뒤 공백 제거·최대 300자)이며 비어 있으면 생략한다. Core는 헤더를 ASCII JSON으로 보낸다(한글은 `\uXXXX`).
TextDecoder가 없는 안경 런타임이 ASCII 헤더만 해석하기 때문이며, 받는 쪽은 일반 JSON 해석으로 원래 문자열을 얻는다. 모르는 필드는 무시한다.

`client_utterance_id`는 Web, `turn_id`·작품 문맥 버전은 Core가 부여한다.
