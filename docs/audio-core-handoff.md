# 오디오–Core 연동 준비

## 이미 정한 방향

| 항목 | 연결 기준 |
| --- | --- |
| 질문 입력 | 16kHz·mono·PCM16LE. VAD의 Float32를 변환하며 입력을 TTS 출력 레이트에 맞춰 바꾸지 않는다. |
| Web–Core 전송 | 제어 JSON + 음성 binary. binary 헤더·시작/끝·크기·순서는 Core의 최종 스키마에 맞춘다. |
| 스트리밍 | 발화 중 STT 입력을 우선 실험하고, 전체 답변 생성 완료 전에 첫 음성을 재생하는 것이 목표다. 현재 구현과는 아래에서 구분한다. |
| RAG 입력 | RAG가 `text_delta`를 제공하고 Voice가 구절로 모은다. Core가 RAG와 Voice의 iterator/task를 연결한다. |
| 상태·취소 | Core가 세션·작품 문맥·턴 발급·취소를 소유한다. Web은 발화 시작 시 로컬 재생부터 즉시 멈추고 `speech_start`로 알리는 방향이다. 이를 받은 Core가 취소 대상을 결정한다. 실제 송수신 연결은 남아 있다. |

## 지금 제공하는 함수와 데이터

| 경계 | 현재 제공하는 것 | 연결 시 할 일 |
| --- | --- | --- |
| 마이크/VAD → Web 연결부 | `onSpeechStart()`, `onSpeechEnd(segment)`, `onVADMisfire()`. 완료 발화는 `SpeechSegment { audio: Float32Array, sampleRate, durationMs }`이며 16kHz다. | Web이 `client_utterance_id`를 연결하고 시작·종료·오탐을 Core 스키마로 전달한다. 현재는 완료 발화를 반환하며 발화 중 PCM 청크 전달은 미구현이다. |
| Web 입력 → Voice STT | `AudioPayload(data=pcm_bytes, sample_rate_hz=16000)` → `await voice.transcribe(audio)` → `TranscriptResult(text, language, provider_interaction_id)`. | Core가 전송 검증·음성 조립 후 raw PCM을 전달한다. WAV 파일을 받는 경로라면 `AudioPayload.from_wav(wav_bytes)`를 쓴다. 현재 STT는 완성 발화의 단발 호출이다. |
| RAG → Voice | `iter_speech(deltas, voice.synthesize, settings, queue_size=2)`에서 `deltas`는 `AsyncIterable[str]`다. | Core가 낭독할 문자열만 전달한다. RAG 상태·sources는 별도로 처리한다. 이미 출력한 텍스트를 수정하는 delta는 현재 구절화 경계와 맞지 않으므로 RAG와 의미를 확인한다. |
| Voice → Core 출력 | `SynthesizedPhrase(index, text, audio)`. `audio`는 `AudioFileResult`이며 `data: bytes`, `mime_type`, `container`, `encoding`, `sample_rate_hz`, `channels`, `sample_count`, `duration_ms`를 제공한다. | Core가 세션·턴·문맥·출력 식별자를 붙이고 실제 포맷과 WAV 바이트를 Web으로 전달한다. `index`는 iterator마다 0부터 시작하는 구절 번호다. 공통 청크 번호로 그대로 취급하지 않는다. |
| Core 출력 → Web 재생 | `AudioReceiver`의 `connect / activate / setContext / receive / finish / cancel / speechStart`가 완성 WAV를 기존 `PlaybackQueue`에 연결한다. 재생 이벤트는 `started / ended / stopped / error`다. | Core의 확정 상태와 수신 WAV를 이 내부 함수로 매핑하는 전송 연결부를 추가한다. 현재 턴·문맥 밖의 음성과 늦은 이전 취소를 차단한다. 로컬 큐의 세대 번호는 서버 `turn_id`가 아니며 함수 입력은 확정된 WS 스키마가 아니다. |

공급자 호출 ID는 Core의 `turn_id`와 별개다. `TranscriptResult.language`는 현재 `None`이며 감지 언어를 추정하지 않는다.
빈 전사는 빈 문자열로 반환하므로 Core가 후속 RAG/TTS 호출을 막는다. UNKNOWN 작품으로 새 해설을 생성하지 않는다.

현재 TTS는 구절 하나의 완성 WAV를 반환한다. 공급자가 생성 중인 PCM 청크를 받는 기능은 미구현이다.
WAV 바이트를 전송 단위로 나누면 Web 연결부에서 해당 구절의 전체 파일을 조립한 뒤 Blob 하나로 큐에 넣는다.
raw PCM 청크를 직접 연속 재생하는 경로는 별도 구현이 필요하다.

### Web에서 먼저 준비한 수신 경계

`AudioTurnRef { sessionId: string, turnId: string, artworkContextVersion: number }`와
`ReceivedPhrase { ref, index, label, audio: Blob }`는 Web 내부 TypeScript 인터페이스다.
Core가 확정한 최신 상태를 순서대로 `connect / activate / setContext`에 적용하고,
완성 WAV만 `receive`에 넣는다. 이 함수가 Core의 턴을 발급하거나 실제 메시지의 신뢰성을 검증하지는 않는다.
문맥 버전은 같은 작품으로 돌아와도 증가시킨다. 네트워크 필드명·타입 대응은 Core 최종 계약에 맞춘다.

구절 번호는 턴마다 0부터 순서대로 받으며 중복·순서 오류는 폐기한다. 재정렬·재전송은 하지 않는다.
`finish(ref, totalPhrases)`는 모든 완성 WAV를 전달한 뒤 적용한다. 전송 청크 수인 `total_chunks`와
WAV 구절 수는 같은 개념이 아니므로 Core에서 어떻게 대응할지 정해야 한다.
수신 개수와 종료 개수가 다르면 오류이며, 개수가 맞아도 마지막 `ended` 전에는 재생 완료가 아니다.

VAD의 발화 시작은 `speechStart(clientUtteranceId)`로 로컬 큐를 먼저 비운다.
이어 호출되는 `onSpeechStart`에 실제 `speech_start` 송신을 붙이고, Core는 자신이 관리하는 활성 턴을 취소한다.
현재 콜백은 Mock 로그만 남긴다. 별도 `interrupt`는 이 끼어들기 경로에 중복 송신하지 않는 방향이며,
발화 없는 정지 기능이 필요하면 용도를 따로 맞춘다. `clientUtteranceId`의 발화 종료·오탐 연결도 실제 송신 연결 때 추가한다.

`/audio-lab.html`에서 정상·취소·턴 교체·문맥 교체·중복 상황을 Core 없이 시험할 수 있다.
수신→재생, 재생 요청→재생, 구절 사이 간격, 로컬 중단 처리 시간을 표시한다.
이는 브라우저 관찰값이며 Bluetooth의 실제 소리 지연과는 구분한다.
호출 방법과 청취 순서는 [수신·재생 README](../apps/web/src/playback/README.md)를 참조한다.

호출 예시와 자원 수명은 [Voice README](../apps/core/src/glance_core/voice/README.md), Web 콜백은 [VAD](../apps/web/src/vad/vad.ts)와 [재생 큐](../apps/web/src/playback/queue.ts)를 참조한다.

## 기존 System Schema와 맞출 부분

System 문서는 `speech_start / speech_end / interrupt / turn_start / turn_end / turn_cancel`을 정의한다.
이 이름을 대조 기준으로 쓰고, 예전 오디오 초안의 `speech.started` 같은 이름을 별도 정본으로 추가하지 않는다.
전체 스키마를 처음부터 요청하기보다 아래 차이와 빠진 전달 세부를 Core 담당자와 맞춘다. 타인의 Notion 페이지는 수정하지 않는다.

| 항목 | System Schema의 현재 내용 | 현재 오디오와 맞출 부분 |
| --- | --- | --- |
| 입출력 포맷 | `sample_rate=24000`, mono, PCM16LE, `chunk_ms=100`. | 후속으로 선택한 입력은 16kHz다. Core 입력에 반영하고 출력 레이트는 독립적으로 선언한다. 100ms는 입력 스트리밍 실험 단위이며 완성 WAV의 크기 제한이 아니다. |
| `turn_id` 타입 | 세션·공통 이벤트·`TurnAccepted`에서 `int`. | [공통 proto](../contracts/proto/glance/v1/common.proto)의 `TurnRef.turn_id`는 `string`이다. Core에서 WS와의 타입·대응을 통일한다. 오디오는 별도 턴 ID를 발급하지 않는다. |
| 세션 시작 | `session_start`가 `session_id / audio_in`을 보내고 `session_end`가 세션 종료를 알린다. | 현재 런타임은 WS 연결 시 Core가 세션을 만들고 `session.created`로 ID를 보낸다. 이 동작을 유지하며 `session_start`를 포맷 협상으로 연결할지, 종료 시 WS도 닫을지 Core에서 정한다. |
| 발화 시작·종료 | `speech_start / speech_end`에 `session_id`만 있다. 시작부터 종료까지 PCM을 보내고 종료 시 STT를 시작한다. | 현재 VAD는 시작·종료·오탐을 알리며 음성은 종료 시 한꺼번에 반환한다. 발화 중 PCM 송신·STT는 미구현이다. `client_utterance_id`, 턴 연결, 접수 전 오탐/취소, 0개 청크·길이 초과·연결 종료를 어떻게 닫는지 맞춘다. |
| 음성 binary | 입력은 PCM이며 출력도 binary다. 발화/턴/구절/청크 식별 헤더와 출력 시작 포맷은 기재돼 있지 않다. | 현재 출력은 완성 WAV다. 다음 연결에서는 구절별 WAV를 전송·재조립해 기존 큐에 넣는 호환 단계를 제안한다. raw PCM 스트림이면 별도 재생 경로가 필요하다. 대상 ID·문맥·순서·샘플 수·각 크기 상한·정체 시 처리를 Core 예시에서 맞춘다. |
| 종료·취소·재생 관찰 | `turn_end`는 `total_chunks / sources`가 붙는 데이터 전송 완료다. `turn_cancel`은 `reason`으로 취소하며 공통 필드에 `turn_id`가 있다. | `turn_end`를 실제 재생 완료로 처리하지 않는다. 브라우저의 `started / ended / stopped / error`를 구절 단위·출력 전체에서 어떻게 통지할지 추가 대응한다. 대상 턴·문맥을 검사하고 늦은 이전 취소가 새 재생을 멈추지 않게 한다. |
| 오류 | `error: { code, message, retryable }`, 일반화된 `STT_FAILED / TTS_FAILED / TIMEOUT` 등. | `VoiceError`의 상세 code·stage·`str(error)`를 Core에서 기존 `ErrorInfo`로 매핑한다. stage/상세 code 공개 여부도 Core에서 통일하고 재시도 가능 여부만으로 자동 재시도하지 않는다. |

위 표는 대조 내용이며 네트워크 이벤트 정의나 구현을 변경한 것은 아니다.

정상 예시는 **발화 시작 → 접수/턴 연결 → 음성 입력·종료 → 최종 전사 → 구절별 출력 → 출력 종료 → 실제 재생 완료**까지 요청한다.
자동 해설은 STT 없이 Core가 턴을 시작하므로 `client_utterance_id`가 없는 출력도 구분한다.
취소 예시는 **접수 전 오탐/취소**, **이전 답변 재생 중 새 발화 또는 작품 변경**, **취소 뒤 늦게 온 음성·취소 통지**의 ID와 종료 상태를 확인한다.

## 완료·취소·용량을 연결할 때

- RAG 정상 EOF, 구절 하나의 합성 완료, 전체 출력 생성·송신 종료, 브라우저 재생 완료를 구분한다. 전체 재생 완료는 정상 출력 종료와 마지막 예상 구절/청크 수신·재생을 확인한 뒤 알린다. 큐가 잠시 빈 것만으로 완료 처리하지 않는다.
- Core가 턴별 파이프라인 task를 소유하고 WS 수신 루프는 계속 실행한다. `iter_speech`를 중도 종료하는 호출부는 `aclosing`으로 닫는다. 다음 결과를 요청해야 다음 합성이 시작되므로 브라우저 재생 완료를 기다린 뒤 요청하는 흐름으로 연결하지 않는다.
- Voice는 `CancelledError`를 전파한다. 입력·합성·자식 task 정리를 연결하고, 한 턴 취소 때문에 다른 턴이 공유하는 SDK 클라이언트 전체를 닫지 않는다. 원격 요청이 즉시 멈추지 않더라도 Core와 Web에서 이전 결과를 폐기한다.
- `VoiceError`의 공개 정보는 `code`, `stage`, `str(error)`, `retryable`이다. `message` 속성은 없으며 `retryable=True`만으로 자동 재시도하지 않는다. Core가 관련 ID와 묶는다. 입력 iterator에서 전달되는 다른 오류도 정상 EOF로 바꾸지 않는다.
- 현재 Core WS는 `receive_text()`와 `PingEvent`만 처리하고 JSON 메시지 한도는 4,096바이트다. binary 입력·음성 이벤트는 수신·검증·라우팅과 함께 추가해야 한다. Web의 현재 `main.ts`도 수신 내용을 JSON으로만 해석한다.
- 현재 제한은 VAD 최대 15초 도달 시 해당 발화 폐기·입력 유지 후 다음 발화 감지, Voice 입력은 여유 구간 포함 최대 15초, 구절 TTS 결과는 WAV 10MiB 이하, Web 큐는 현재·대기 합계 20개·32MiB다. 상한 폐기는 완료 발화나 추론 오류로 전달하지 않는다. 서로 다른 제한이며 전체 시스템 메모리 상한은 아니다. 네트워크 재조립·생성·송신·재생의 적재량도 별도로 맞춘다.
- 100ms 입력·32KiB 청크 상한·접수 3초 등의 기존 수치는 스트리밍 실험 제안이다. 완성 WAV의 허용 크기나 현재 런타임 설정으로 그대로 적용하지 않는다.

생산자·소비자와 문서의 실제 변경은 다음 연결 작업에서 함께 반영한다. 정상 왕복과 취소·늦은 출력 폐기를 확인할 때까지 Web–Core 연동 완료로 표시하지 않는다.

