# 오디오–Core 연동

2026-11-11 Web의 [해설 보류·복귀 모의 실험과 Core 전달 사항](audio-intent-handoff.md)을 추가했다. 수동 판별 실험은 기존 Core 이벤트를 요청 O 선택 뒤에만 전송한다. 아래 기본 즉시 취소·제공 처리 정책은 유지하며, 실제 의도 판별 연결에 필요한 변경은 전달 문서에서 구분한다.

Web은 [Core PR #6](https://github.com/Team-Emergency-Crop/glance-to-all/pull/6)의 `/ws/session`에 맞춰 연결한다.
2026-10-31 검증 대상 Core는 `9ce972c`였으며, 당시 미병합 코드 실행은 `.runtime/core-voice-ws-qa` worktree로 분리했다.
2026-11-02 작업 브랜치에 `origin/main`의 `bd28496`을 merge했다. Core 음성 턴·작품 문맥·RAG 호출 연결이 포함되며, 기본 RAG 구현은 아직 FakeRag다.
Core가 세션·턴·취소를 소유하며 Web은 VAD 입력과 수신 WAV를 기존 재생 큐에 연결한다.

이 문서는 Web–Core와 초기 AIUI Agent의 PCM/WAV 연동을 기록한다.
최종 AIUI의 전사 입력·텍스트 구절 출력·해설 보류 정책은 [GTA 최종 아키텍처](architecture.md)를 참고한다.
작업 전 현재 입력·출력 계약과 [자동 해설 정책](#자동-해설-정책)을 확인하고, 합의된 정책과 미구현인 연결을 구분한다.
초기 안경 앱의 PCM/WAV 입출력은 [AIUI 안경 클라이언트](#aiui-안경-클라이언트)에 정리한다.
통합 클라이언트 담당자는 카메라·통합 화면을, Audio 담당자는 마이크·VAD·음성 수신·재생과 결과 전달을 맡는다.
2026-11-03 연결 소유권 합의: WS 연결은 기존 `CoreAudioSocket`이 소유하고, 카메라는 읽기 전용 `core.sessionId`로 Core가 발급한 ID를 받아 HTTP 업로드에 사용한다. 별도 WS를 만들지 않는다.
`core.sessionId`는 `session.created`를 받은 열린 연결에서만 문자열이며, 연결 전·연결 대기·종료·실패·dispose 후에는 `null`이다. 재연결은 새 ID를 사용한다.
카메라 담당자는 `onState(state, message, sessionId)` 알림으로 업로드를 시작·중단하고, 종료 시 진행 중 요청을 취소하며 이전 세션의 늦은 응답을 버린다.
오디오 실험실에 카메라를 추가하는 것은 필수 구현이 아니다.

## 관람 시작의 Web 준비

2026-11-01, 오디오 실험실의 실제 Core 경로는 **관람 시작** 한 번으로 Core·마이크·VAD를 준비한다.
`VisitSession`은 최초 클릭에서 기존 MicrophoneSession의 AudioContext 활성화를 시작하고,
Core 세션과 마이크가 모두 준비된 뒤 같은 stream/context로 VadSession을 시작한다. VAD 시작까지 끝나야 입력 준비 완료다.
마이크 버튼은 Core 없는 단독 실험용으로 유지하며 관람 중에는 잠근다.

관람 종료·최초 준비 실패·Core 연결 중단·탭 숨김·실험 전환은 입력·감지·출력과 연결을 정리한다.
정리 중 중복 시작을 막고 권한·모델의 늦은 결과를 적용하지 않으며, 탭 복귀 뒤에도 명시적 재시작이 필요하다.
서버의 턴별 음성 오류는 표시하고 다음 질문을 기다리는 기존 동작을 유지한다.

2026-11-02부터 준비 완료 후 마이크·VAD 장애는 **입력만 중단·복구**한다.
Core 연결과 작품 문맥, 이미 제출한 질문의 응답·수신 큐를 유지하며 미완성 발화만 기존 `speech_misfire`로 닫는다.
입력 정리 후 **음성 입력 다시 연결**로 같은 Core 세션에서 마이크·VAD만 재준비한다. 복구 실패도 세션을 닫지 않는다.
입력 중단·복구 중에는 음성 질문·끼어들기가 불가능하지만 재생 중단·관람 종료는 가능하다. 끊긴 이전 응답을 자동 재개하지 않는다.
권한·모델 결과는 입력 시도별로 구분하며, 복구 중 관람 종료·Core 종료는 전체 정리로 처리한다.
새 WebSocket 이벤트나 Core 턴 처리 변경은 없으며, Core에 입력 가능 상태를 통지할지는 자동 해설 연결에서 별도로 결정한다.

이 준비 완료는 작품 확정·관측 후 자동 해설이나 실제 응답 재생 허용을 뜻하지 않는다.
Web 준비 상태의 Core 통지, 작품 미확정 시 질문 처리와 작품 문맥 이벤트는 후속 통합에서 연결한다. 발화 없는 턴의 Web 수용 조건은 아래와 같다.
이번 변경은 새 WebSocket 이벤트나 Core 상태 정책을 추가하지 않는다.

## 현재 입력 계약

| 단계 | Web이 보내는 내용 |
| --- | --- |
| 최소 발화 조건 충족 | VAD의 `onSpeechRealStart`에서 `{ type: "speech_start", client_utterance_id }`. Web이 발화 UUID를 만들고 로컬 출력을 먼저 중단한다. 후보 감지 `onSpeechStart`에서는 전송·출력 중단을 하지 않는다. |
| 정상 완료 음성 | 16,000Hz·mono·PCM16 little-endian raw binary 한 메시지. WAV 헤더 없이 패딩 포함 최대 480,000바이트다. |
| 발화 종료 | `{ type: "speech_end", client_utterance_id, byte_length }`. binary를 보낸 다음 실제 바이트 수로 보낸다. |
| 짧은 오탐 | `onVADMisfire`에서 후보만 폐기한다. Core 이벤트·PCM을 보내지 않고 기존 해설·응답을 유지한다. |
| 15초 상한 폐기 | 이미 `speech_start`를 보냈다면 같은 발화 ID의 `{ type: "speech_misfire", client_utterance_id }`로 닫는다. PCM·정상 종료는 보내지 않고 마이크·VAD는 유지한다. |
| 진행 중 마이크 종료 | 미제출 입력만 같은 `speech_misfire`로 닫는다. 이미 제출한 응답은 받을 수 있다. |
| 응답 중단·재생 오류 | 로컬 큐를 비우고 해당 턴의 후속 출력을 무시한다. 진행 중인 질문은 같은 발화 ID의 `speech_misfire`도 보낸다. 현재 턴의 재생 오류는 `playback_abort(error)`, 사용자가 직접 누른 중단은 `playback_abort(stopped)`로 턴당 한 번 알린다. |
| 정상 재생 완료 | `{ type: "playback_end", turn_id }`. `turn_end`의 구절 수를 대조하고 마지막 정상 `ended`까지 확인한 뒤 턴당 한 번 보낸다. 취소·오류에는 보내지 않는다. |

입력 이벤트에 별도 `session_id`나 포맷 필드를 추가하지 않는다. Core 모델은 추가 필드를 거절한다.
일반 PCM 질문의 STT는 발화 종료 후 단발 호출이며 발화 중 PCM 청크 전송은 구현하지 않았다.
Voice의 `AudioPayload`는 Core가 검증한 raw PCM을 받으며 입력 레이트를 TTS 출력에 맞춰 바꾸지 않는다.

### AIUI 클라이언트 STT 입력

`session.created.capabilities.text_input === true`인 Core에는 `speech_start` 뒤 같은 ID의
`{ type: "question_text", client_utterance_id, text }`를 한 번 보낼 수 있다. 최종 전사만 제출하며
앞뒤 공백 제거 후 1~1,000자, 전체 JSON은 기존 UTF-8 4KiB 상한이다. PCM과 혼용하지 않는다.
Core는 기존 턴에서 `run_transcribed_turn`으로 RAG·TTS를 실행하고 기존 WAV 프레임을 보낸다.
빈 전사·취소는 `speech_misfire`이며, 이미 제출한 전사를 재전송해도 다시 생성하지 않는다.
세션·작품·자동 해설·취소 정책과 PCM 입력은 유지한다. 서버 STT를 실행하지 않아 `stt_ms`는 생략한다.

클라이언트의 탭 시작/종료·인식 종료·제출·첫 WAV 수신·첫 재생 예약·종료 기록과 서버 timings를
session_id/turn_id로 연결한다. 서로 다른 시계의 절대 시각을 빼지 않는다. 첫 재생 예약은 스피커
첫 소리의 실측이 아니다. 실행·수집·p50/p95·CER/WER 절차는 [AIUI 안경 앱](../apps/glasses/README.md)에 있다.

## STT 지연 단축 측정

2026-11-20 기준 질문의 말끝 → 첫 소리는 약 6.8초이며 말끝 대기 1.4초와 STT 1.2~1.4초가 직렬로 들어간다.
말끝 대기 1,400ms는 유지한다(1,000ms에서 한국어 질문이 둘로 쪼개짐).

**말끝 무음 잘라 보내기: 적용하지 않음.** vad-web은 앞 여유 0.8초와 말끝 대기 무음(1,400ms 설정 시 43프레임·1,376ms)을 포함한 전체 버퍼를 넘긴다.
같은 녹음 5개(2.8~6.4초)를 끝에서 1.1초 잘라 무음 300ms만 남겨 Gemini STT를 51회 호출했다. 중앙값은 1,476 → 1,359ms(−117ms, 파일별 차이 중앙값 −106ms)로 판단 기준 0.2초에 못 미쳤고 호출 간 편차(1.0~1.8초)보다 작았다.
음성 길이는 STT 시간에 거의 영향이 없었다. 전사는 2개 파일의 첫머리 감탄사("어"/"음")만 달랐다. 로컬 PC에서 공급자를 직접 호출한 값이라 서버 `stt_ms`와 절대값을 비교하지 않는다.

**STT 미리 시작: 사전 측정 완료, 후보 발화(`candidate_*`) 경로는 Core·Web 구현(Core 기본 꺼짐), 일반 질문(`speech_*`) 경로는 미구현.** 말끝 대기 중 침묵이 0.5초(16프레임·512ms) 이어지면 그때까지의 음성으로 STT를 먼저 시작하고,
말끝 대기 안에 다시 말하면 그 결과를 버린다. 재사용하면 STT 결과를 최대 약 0.86초 일찍 받는다. 버린 발화는 종료 후 기존처럼 STT를 다시 하므로 늦어지지 않는다.
버려지는 호출이 공급자 한도(STT 모델 분당 10회, 키가 아닌 프로젝트 단위)를 소모하므로 발화당 미리 보내기는 1회로 제한한다(최악 STT 2회).

`/audio-lab.html`은 VAD 확률만으로 이 지점을 세어 로그에 남긴다(`EARLY_STT_PAUSE_MS`, `EARLY_STT_MAX_DRAFTS`, `vad/pause-probe.ts`). Core에는 보내지 않는다. 관람 화면은 같은 지점에서 후보 발화의 `candidate_draft`를 보낸다(아래 계약).
PC 마이크로 작품 질문 23회를 측정했다.

| 발화 유형 | 발화 | 재사용 | 버림 | STT 호출(기존) |
| --- | ---: | ---: | ---: | ---: |
| 한 번에 말한 짧은·긴 질문 | 11 | 11 | 0 | 11 (11) |
| 중간에 머뭇거린 질문 | 6 | 3 | 3 | 9 (6) |
| 두 마디로 이어 말한 질문 | 6 | 4 | 2 | 8 (6) |
| 합계 | 23 | 18 | 5 | 28 (23), 1.22배 |

머뭇거림이 절반인 구성이므로 실제 관람 비율은 배포 후 턴 기록으로 확인한다. 512ms·발화당 1회로 Core 연결을 제안한다.
아래는 Core에 구현된 계약이다(후보 발화 경로만). 정본은 `api/events.py`다.

- 켜기: Core 환경 변수 `CANDIDATE_EARLY_STT_ENABLED=1`(기본 꺼짐, `CANDIDATE_INPUT_ENABLED`가 켜져 있을 때만). 켠 연결의 `session.created.capabilities`에 `early_stt: true`가 추가된다. 꺼져 있으면 필드를 보내지 않아 기존 wire와 같다. Web은 `early_stt === true`일 때만 `candidate_draft`를 보낸다.
- `{ type: "candidate_draft", client_utterance_id, byte_length(누적) }`: 후보 중 0.5초 무음에 보낸다(Web은 발화당 1회로 제한). Core는 그때까지 받은 PCM으로 STT task를 바로 시작한다. 켜지 않은 Core는 이 이벤트를 오류 없이 무시한다(`candidate_input`이 꺼진 Core는 다른 `candidate_*`처럼 `UNSUPPORTED_EVENT`). 후보가 없거나 id가 다르거나, `byte_length`가 지금까지 받은 누적 길이와 다르거나 홀수이면 무시한다. 같은 후보에 이미 draft가 있으면 이전 draft task를 취소하고 새로 시작한다(새 draft가 이전 것을 대체).
- `candidate_end.byte_length`가 최신 draft와 같으면 그 전사를 재사용한다(STT 재호출 없음, 진행 중이면 끝날 때까지 기다림). 다르면 draft를 취소·폐기하고 최종 PCM으로 STT 1회. draft가 실패·시간 초과이면 `candidate_end`에서 한 번만 다시 시도한다. STT 호출마다 `CANDIDATE_STT_TIMEOUT_S`(기본 2초)가 적용된다.
- 전사 처리는 기존과 같다. 빈 전사는 `ignore`, 내용이 있으면 보류 턴 취소 후 같은 전사로 새 턴이며, 결과 이벤트 순서는 draft와 무관하게 `candidate_end` 이후에만 시작한다.
- 새 후보·`candidate_cancel`·작품 변경·보류 턴 교체·연결 종료에서 진행 중인 draft task를 취소하고 늦은 결과는 버린다(판별 중이면 `CANDIDATE_INVALIDATED`).
- 기록: `candidate_result` 로그 1줄 끝에 `stt_wait_ms`(`candidate_end` → 전사 사용 가능), `stt_drafts`(미리 시작한 수, 대체된 것 포함), `stt_drafts_wasted`(쓰지 못하고 버린 수)가 붙고, 같은 값이 `candidate_result.timings`와 요청으로 이어진 턴의 `timings`(턴 기록)에도 남는다. draft가 `candidate_end` 전에 폐기된 경우는 `candidate_draft_wasted` 로그 1줄만 남는다. 꺼져 있어도 `stt_wait_ms`는 기록되고 `stt_drafts`는 0이므로 켠 경우와 비교할 수 있다. `stt_ms`는 실제로 쓴 STT 호출의 소요 시간이다.
- Web(관람 화면): `early_stt === true`인 연결의 후보 발화에서 위 지점(512ms, 발화당 1회)에 그때까지의 PCM과 `candidate_draft`를 보낸다. 이 PCM은 VAD가 최종 제출하는 구간의 앞부분과 같도록 vad-web 발화 버퍼와 같은 프레임을 모은 것이다. draft 뒤 다시 말하지 않았으면 남은 무음을 보내지 않고 draft와 같은 `byte_length`로 `candidate_end`를 보내며, 다시 말했으면 나머지 PCM만 보내고 전체 길이로 닫는다. 최종 구간의 앞부분이 draft와 다르면 후보를 취소하고 해설을 재개한다. `candidate_result` 로그에 `stt_ms`·`stt_wait_ms`·`stt_drafts`·`stt_drafts_wasted`를 함께 남긴다. 관람 화면의 "STT 미리 시작" 토글을 끄면 Core가 지원해도 draft를 보내지 않는다(Core 로그 `stt_drafts=0`). 서버 설정·재배포 없이 켠/끈 경우를 비교하는 용도이며, 선택은 브라우저에 기억된다.
- 아직 없는 것: `speech_draft`와 일반 질문 경로, 실제 STT 환경에서의 켠/끈 경우 측정.

## 출력과 식별자

- `session.created`는 기존 flat JSON이며 Core가 세션 ID를 발급한다. 연결 준비는 최대 15초 기다린다.
- `turn_start`, `transcript`, `turn_end`, `turn_cancel`, `error`는 `{ event_id, seq, session_id, type, ts, payload }` 봉투다.
- `turn_start.payload.turn_id`는 Core가 발급한다. `client_utterance_id`가 있으면 최신 Web 발화와 일치하는 턴만 활성화하며, `null`이거나 생략되면 자동 해설 턴으로 수용한다. 빈 문자열·잘못된 타입은 오류다.
- 녹음 중이거나 질문 응답 전송을 기다리는 동안에는 자동 해설 시작을 무시한다. 질문의 `turn_end`·`turn_cancel`·오류 후에는 다음 자동 해설을 수용할 수 있다. `turn_end`를 재생 완료로 바꾸지는 않는다.
- `seq`는 제어 이벤트 순서다. WAV 순서 `chunk_seq`와 구분하며 이전 세션·발화·턴 결과는 버린다.

출력 한 메시지는 **`[4B unsigned big-endian JSON 길이][UTF-8 JSON 헤더][완성 WAV]`**다.
JSON 헤더는 `session_id`, `turn_id`, `chunk_seq`, `mime_type`, `sample_rate_hz`, `sample_count`, `duration_ms`를 담는다.
`core-socket.ts`가 헤더 길이·타입·메타데이터·PCM16 mono WAV 내용과 바이트 범위를 검사한다.
출력 레이트는 헤더와 WAV에 선언된 값을 유지하며 입력의 16kHz로 다시 변환하지 않는다.

현재 `chunk_seq`는 턴별 완성 WAV 번호 0, 1, 2, …이고 `turn_end.total_chunks`는 그 WAV 개수다.
Core는 `stream=True`로 받은 24kHz 모노 PCM16을 WAV로 묶어 즉시 전송한다. 구절의 첫 WAV는 첫 소리를 앞당기도록 250ms, 이후는 1초 분량이다. 마지막 조각은 더 짧을 수 있고, 구절 하나가 여러 WAV가 된다.
첫 WAV가 짧아져 `tts_first_chunk_ms`는 첫 250ms 준비 시간이 되므로 1초 청크 때의 값과 직접 비교하지 않는다.
기존 WAV 프레임 형식과 취소 정책을 유지한다. Web은 최대 3개 WAV를 미리 디코딩해 24kHz `AudioContext`의 인접 시각에 예약하며, 취소 시 현재·미래 노드를 모두 중단한다. 첫 시작·버퍼 부족 후 재개에만 30ms 여유를 두고, 청크 사이에는 추가 간격을 넣지 않는다. Core와 컨텍스트의 레이트를 맞춰 청크별 리샘플링 경계 왜곡을 피한다. 실기기 청취와 버퍼 부족 시의 동작은 별도 확인한다.
완성 Blob 한 개씩 `AudioReceiver.receive`에 넣고 재생을 요청한다. 중복은 무시하고 번호 누락·용량 초과는 턴을 취소한다.
`turn_end`는 **서버 전송 종료**다. 개수를 대조한 뒤 마지막 `ended`까지 확인해야 Web에서 재생 완료다.
빈 전사는 오디오 없이 `total_chunks: 0`으로 끝난다. 정상 완료는 아래 [자동 해설 이벤트 계약](#자동-해설-이벤트-계약)의 `playback_end`로 알린다.

Core는 아직 `artwork_context_version`을 보내지 않으므로 Web 내부 버전 0을 쓴다. 발화 없는 턴의 수신·재생은 Web에서 지원하지만 작품 문맥의 최신 여부는 검사하지 못한다.
작품 인식과 실제 자동 해설을 통합할 때 Core의 문맥 버전과 작품 전환 이벤트를 연결해야 한다.
같은 작품으로 돌아와도 증가하는 문맥 버전과 `artwork_id`는 후속 통합 대상이다.

## 취소와 오류

새 `speech_start`에서 Core는 이전 턴을 취소하고 `turn_cancel(reason: barge_in)`을 보낸다.
짧은 오탐은 Core 입력을 열지 않으므로 취소 이벤트도 보내지 않는다. 이미 확인된 발화의 상한 폐기는 `speech_misfire`로 닫으며 Core의 취소 사유는 현재 `misfire`다. 이전 응답을 되살리지 않는다.
Web은 Core 취소 응답을 기다리지 않고 로컬 출력을 먼저 멈춘다. 이전 턴의 늦은 음성·전사·종료·취소·오류가 새 턴을 건드리지 않게 한다.

2026-11-07부터 발화 후보와 최소 발화 조건 충족을 분리한다. `onSpeechStart`는 표시·음성 수집만 수행하고,
`onSpeechRealStart`에서만 한 번 Core 입력을 열어 끼어들기를 적용한다. `onSpeechEnd`는 확인된 발화의 전체 음성을 제출한다.
현재 `minSpeechMs: 400`·V5 32ms 프레임 기준으로 연속 음성 감지 시 후보→확인은 352ms이며, 기기 처리 지연은 별도다.
이 조건은 짧은 오탐을 거를 뿐 착용자·질문 의도를 확인하지 않으므로 길게 감지되는 주변 대화는 여전히 중단을 일으킬 수 있다.
통합 화면은 후보 시작 시 첫 `RECOGNIZED` 수신 여부를 판단한다. 인식 전에 시작된 후보는 수집 도중 인식돼도 질문으로 승격하지 않으며, 다음 새 후보부터 받는다. 모델 감지·마이크는 계속 유지한다.

Core의 입력 오류는 `client_utterance_id`·`turn_id`로 연결한다. `VOICE_NOT_CONFIGURED`, STT/TTS 오류 등을 표시하며 자동 재시도하지 않는다.
서버 턴 오류 후에는 다음 질문을 받을 수 있다. 연결 종료·잘못된 프레임에서는 입력·출력을 정리하고 사용자의 재연결을 기다린다.
턴 생성 경로의 `error.payload`에는 선택적 `stage`와 `artwork_id`가 추가된다. `stage`는 `stt`(음성 인식), `rag`(검색·해설 생성), `tts`(합성), `send`(이벤트·WAV 전송), `turn`(그 밖의 턴 처리)이며 Voice 입력 검증 오류는 `input` 등 기존 Voice 단계명을 사용한다. 이전 Core에서 필드가 없거나 입력 오류 등으로 값이 `null`이어도 Web은 기존 오류를 표시한다.
통합 화면·오디오 실험실의 이벤트 로그는 턴 시작의 세션·작품·턴 ID, 취소 사유, 전송 완료 WAV 수를 표시한다. 오류에는 제공된 단계·작품·턴 ID·재시도 가능 여부를 덧붙인다. `retryable`은 재시도 가능 안내이며 실제 재시도 여부는 각 턴 정책을 따른다. 서버는 같은 ID·단계·오류 코드를 기록하고, 예상하지 못한 예외 원문은 서버 traceback에서만 확인한다. 전송 완료는 재생 완료가 아니다.
탭 숨김·페이지 이탈·HMR·로컬 파일 분석·모의 실험·녹음 다시 듣기로 전환해도 실제 연결을 정리한다.
`main.ts`의 개발용 ping 화면은 binary를 JSON으로 해석하지 않고 크기만 표시한다. 음성 재생은 오디오 실험실을 쓴다.

입력 15초, TTS 요청당 출력 PCM 10MiB, Web 현재·대기 합계 256개·32MiB는 서로 다른 제한이다.
짧은 WAV 청크로 항목 수가 늘어나므로 Web의 개수 상한만 확장하고 바이트 상한은 유지한다.
Web의 검사만으로 서버 WS의 수신 전 최대 메시지 크기를 보장하지 않는다. Core 배포 실행에서 별도로 정한다.

## 자동 해설 정책

2026-11-02 정리하고 2026-11-03 재확인한 **합의된 동작 정책**이다.
자동 해설의 시작 조건·발화 ID 생략·재방문 규칙은 합의된 내용이다. Web은 무발화 턴 수용과 정상 완료의 `playback_end` 송신을 지원한다. Core의 자동 해설 시작·작품별 제공 기록은 PR #60에서 구현했으며 실제 통합 검증은 남아 있다.
이 절은 위의 현재 송수신 계약과 검증 결과를 변경하지 않는다. 이벤트 이름·payload·취소 요청 형식은 Core와 Web이 구현에 맞춰 연결하며, 동작 정책 자체를 다시 미정으로 두지 않는다.

Core는 세션 안에서 현재 작품·문맥 버전, 턴·취소 상태, 작품별 대화 이력과 자동 해설의 진행·제공 처리 여부를 관리한다.
RAG·Voice는 Core가 전달한 작품 문맥·질문·텍스트를 처리하며 관람 세션 상태를 직접 소유하지 않는다.

- 자동 해설: 작품 확정 → Core가 해당 `artwork_id`의 자동 해설 진행·제공 기록 확인 → 미제공이고 진행 중이 아니면 새 `turn_id` 발급 → RAG 해설 생성 → TTS → Core 전송 → Web 재생. 발화가 없으므로 `client_utterance_id`는 없으며 Web이 가짜 발화 ID를 만들지 않는다.
- 추가 질의: Web VAD 최소 발화 조건 충족에서 발화 ID 생성 → Core 새 턴과 연결 → 질문 PCM·`speech_end` 제출 → STT → 작품 문맥·전사 텍스트로 RAG 호출 → TTS → Web 재생.
- 두 출력은 같은 턴 기반 수신·재생 경로를 사용한다. 별도 종류 필드는 필수로 두지 않되, Core는 턴과 작품·작업 목적의 연결을 기억한다.

같은 작품을 계속 보거나 잠깐 추적이 끊겼다가 다시 잡혀도, 해설이 진행 중이거나 자동 제공 처리됐다면 새 자동 해설을 생성하지 않는다.
자동 제공 기록은 세션 안의 `artwork_id`를 기준으로 유지한다. A→B→A 재방문은 A의 작품 정보·대화 이력·제공 기록을 복원한다.
A가 이미 자동 제공 처리됐다면 반복하지 않고, 미제공이고 진행 중도 아니라면 같은 시작 조건을 적용한다.
이전 문맥 버전·취소한 턴·음성을 되살리지 않는다. 명시적인 재설명 요청은 새 턴으로 처리한다.

**자동 제공 처리됨은 정상 재생 완료와 다른 정책 상태**다. 최초 자동 해설의 결과를 다음처럼 기록한다.

| 종료 상황 | 자동 제공 처리 | 재생 결과 |
| --- | --- | --- |
| 전체 음성 정상 재생 완료 | O | 정상 완료 |
| 사용자 발화로 자동 해설 중단 | O | 사용자 발화로 중단 |
| 명시적 중단·작품 전환 등 오류가 아닌 중단 | O | 해당 사유로 중단 |
| 생성·전송·재생 오류 | X | 실패 |

오류가 아닌 중단은 자동 제공 처리한다. 사용자가 이미 작품을 알고 질의만 하려는 의도일 수 있으므로 자동으로 반복하지 않으며, 다시 듣고 싶은 경우에는 명시적인 재설명 요청을 받는다.
질문·재설명 턴의 결과로 기존 자동 제공 기록을 덮어쓰지 않는다. 중단을 Web의 `completed`나 정상 재생 완료 통지로 바꾸지는 않는다.

정상 완료는 `turn_end` 수신·예정된 WAV 전체 수신·마지막 구절의 정상 `ended`·현재 재생과 대기 큐의 소진을 모두 확인한다.
TTS 생산 버퍼나 재생 큐가 잠깐 비었거나, 취소·오류로 큐를 비운 사실만으로 정상 완료를 판단하지 않는다.
재생 결과·중단 사유를 세션·턴·문맥에 연결해 Core가 해당 작품의 제공 여부를 갱신하며, 중복·이전 턴의 통지가 새 턴을 변경하지 않도록 한다.

자동 해설 중 사용자 발화가 `onSpeechRealStart`로 확인되면 Web은 Core 응답 전에 현재 재생·대기 큐를 정리한다. 후보·짧은 오탐에서는 해설과 Core의 자동 제공 상태를 건드리지 않는다.
Core는 이전 생성 작업을 취소하고 `turn_cancel`로 알린 뒤 새 발화 ID에 연결한 턴을 발급한다. `turn_end`는 서버 전송 종료 의미로 유지한다.
RAG·TTS 생성 중이거나 전송·재생 대기 중인 이전 출력은 폐기하며, 취소가 늦게 반영돼 도착한 출력도 전달·재생하지 않는다.
서버 전송이 끝났더라도 Web 재생이 남아 있으면 같은 중단 정책을 적용한다.

최초 관측이 UNKNOWN·UNCERTAIN이면 작품 미확정 상태를 유지한다. 고정된 미식별 안내는 RAG 없이 Core가 문구를 TTS에 전달할 수 있다.
이 안내를 특정 작품의 자동 해설 제공 기록으로 남기지 않는다. UNKNOWN·UNCERTAIN은 내부적으로 구분하고 UNKNOWN 작품으로 새 해설을 생성하지 않는다.

명시적 관람 종료·탭 숨김과 연결 실패를 구분해 전달해야 한다. Core가 알 수 없는 Web 재생 오류·중단도 결과 통지에 포함하며, 연결 실패를 정상 중단으로 간주하지 않는다.
미식별 안내의 시점·반복 억제와 오류 후 재시도 조건은 추가로 정한다.
구현 시 검증할 항목은 [자동 해설 연동 검증 예정](../apps/web/tests/README.md#자동-해설-연동-검증-예정)에 정리한다.

## 자동 해설 이벤트 계약

2026-11-03 [Core PR #60](https://github.com/Team-Emergency-Crop/glance-to-all/pull/60)의 `093e8f4`에서 문서와 `api/events.py`·수신 처리를 확인했다. 이 브랜치는 Web 변경을 반영하며, 배포 시 `playback_end`를 수용하는 Core 버전이 먼저 준비돼야 한다. 이전 Core는 이 이벤트를 거절한다.
이벤트 봉투는 기존과 같고 `seq`를 공유한다. 이벤트 이름 정본은 Core `api/events.py`다.

| 방향 | 이벤트 | 계약 |
| --- | --- | --- |
| Core → Web | `turn_start` | 기존 payload에 `trigger: auto_commentary \| user_speech`와 `artwork_id`(작품 미확정·미식별 안내는 `null`)를 추가한다. 자동 해설의 `client_utterance_id`는 `null`이다. Web은 기존 발화 ID 분기를 유지하며 추가 필드를 허용한다. |
| Core → Web | `turn_cancel` | 작품 전환 취소 사유 `artwork_changed`를 허용한다. Web은 해당 턴의 출력을 중단한다. |
| Web → Core | `playback_end` | flat JSON `{"type":"playback_end","turn_id":"..."}`. 정상 청취 완료만 알린다. 추가 발화 ID·세션 ID·payload 봉투를 붙이지 않는다. |
| Web → Core | `playback_abort` | flat JSON `{"type":"playback_abort","turn_id":"...","outcome":"error"\|"stopped","reason":"..."}`. `error`는 재생·수신 오류(`reason`: `playback_error`), `stopped`는 사용자의 명시적 중단(`reason`: `user_stop`)이다. `reason`은 1~128자 로그용 코드이며 정책에는 쓰지 않는다. |

`AudioReceiver.onChange`의 snapshot을 `core.observeReceiverState(snapshot)`에 전달한다. 현재 Core 세션·턴·문맥의 `completed`에서만 통지하고 수신 턴을 닫아 중복 전송을 막는다. 오디오 실험실은 이 연결을 적용했으며 통합 클라이언트도 같은 호출을 연결한다.
`completed`는 `turn_end`의 구절 수 일치와 전체 정상 재생 종료를 모두 요구한다. WAV 재생이 먼저 끝났으면 `turn_end`까지 기다리며, 정상 0개 출력도 수신부의 완료 기준을 따른다.
취소·오류·연결 종료·이전 턴의 늦은 종료는 통지하지 않는다. 송신 실패는 연결 오류로 처리하며 자동 재전송하지 않는다.

Core는 현재 자동 해설 턴의 `playback_end`만 `auto_done`에 반영하며, 사용자 턴의 통지와 교체·취소된 턴의 늦은 통지는 무시한다. Web은 질문·자동 해설에 같은 정상 완료 경로를 사용한다.
사용자 끼어들기는 기존 `speech_start`로 Core가 제공 처리하므로 `playback_end`로 대신 알리지 않는다.

세 종류를 구분한다.

| 상황 | Web 통지 | Core의 자동 제공 처리 |
| --- | --- | --- |
| 정상 청취 완료 | `playback_end` | O |
| 오류 아닌 명시적 중단 | `playback_abort(stopped)` | O |
| 재생·수신 실패 | `playback_abort(error)` | X. 해당 작품의 `auto_attempts`를 1 늘린다. |

Core는 `playback_abort`도 현재 자동 해설 턴의 `turn_id`일 때만 처리한다. 사용자 턴·교체·취소된 턴·알 수 없는 `turn_id`와 같은 턴의 중복 통지는 로그만 남기고 무시한다.
처리하면 현재 자동 해설 턴 상태를 비우므로, 이후 `speech_start`나 후보 request가 와도 이 턴 때문에 작품이 제공 처리되지 않는다. 아직 생성·전송 중이면 턴 task를 정리하며 Web이 이미 멈췄으므로 `turn_cancel`은 보내지 않는다.
`error` 뒤 같은 작품이 다시 확정되면 생성 오류와 같은 `auto_attempts` 한도(`MAX_AUTO_RETRIES`)까지 다시 해설한다. 같은 작품이 계속 확정된 상태에서는 다시 시도하지 않는다.
오류 통지보다 사용자 발화가 먼저 도착하면 그 발화가 이미 제공 처리했으므로 늦은 `error`로 되돌리지 않는다. 연결 끊김은 어느 통지도 보내지 못하며 정상 중단으로 보지 않는다.

Core 규칙(세션별 상태 `auto_done`, `auto_attempts`)

- 작품이 확정되고 `auto_done`에 없고 진행 중인 사용자 턴이 없으면 고정 질문 → RAG → TTS로 자동 해설 턴을 시작한다(`trigger=auto_commentary`). 이미 `auto_done`인 작품은 다시 확정돼도 해설하지 않는다.
- `playback_end`의 `turn_id`가 현재 자동 해설 턴일 때만 그 작품을 `auto_done`에 넣는다. 교체·취소된 턴의 늦은 통지와 사용자 턴의 통지는 무시한다.
- `speech_start`로 자동 해설이 끊기면(`barge_in`) 그 작품을 `auto_done`에 넣고, 새 턴은 `trigger=user_speech`와 그 `client_utterance_id`로 발급한다.
- 자동 해설 중 다른 작품이 확정되면 이전 턴을 `artwork_changed`로 취소하고 이전 작품을 `auto_done`에 넣은 뒤, 새 작품이 `auto_done`에 없으면 새 해설을 시작한다.
- 오류(`error`)로 끝나면 `auto_done`에 넣지 않는다. 작품마다 오류 후 같은 작업 안에서 새 `turn_id`로 최대 1회만 다시 시도하고, 한계를 넘으면 더 시도하지 않는다.
- `playback_abort`의 `turn_id`가 현재 자동 해설 턴일 때만 처리한다. `stopped`는 그 작품을 `auto_done`에 넣고, `error`는 넣지 않고 `auto_attempts`만 1 늘린다.
- 첫 인식이 UNKNOWN·UNCERTAIN(확정 작품 없음)이면 RAG 없이 고정 안내 "식별할 수 없습니다."를 TTS로 보낸다. NO_ARTWORK가 나오기 전까지 한 번만 보내며 `auto_done`에는 넣지 않는다.
  이 턴은 `trigger=auto_commentary`, `artwork_id=null`이다.
- 질문 턴에서 RAG가 `ArtworkIdentificationRequired`를 보내면 같은 안내를 TTS로 보내고 `turn_end`로 정상 종료한다. 사용자 질문은 history에 남기고 안내는 넣지 않는다. 재생 대기는 다른 답변과 같다. 이 안내도 `NO_ARTWORK` 전까지의 미식별 안내 한 번으로 세어, 재생 뒤 UNKNOWN·UNCERTAIN 관측이 같은 문구를 다시 읽지 않는다.
- 음성 설정(`GEMINI_API_KEY`)이 없으면 해설 턴을 시작하지 않는다.
- 확정·해제 기준은 환경 변수 `ARTWORK_CONFIRM_FRAMES`(기본 1)와 `ARTWORK_CLEAR_FRAMES`(기본 5)로 바꾼다. 세션을 만들 때 읽는다.

사용자 턴이 서버에서 생성·전송 중이면 자동 해설을 시작하지 않고(작품은 `auto_done`에 넣지 않는다), 전송이 끝난 턴은 `playback_end` 또는 `playback_abort`를 받을 때까지(또는 남은 재생 길이에 `PLAYBACK_END_GRACE_SECONDS`를 더한 한계 시각까지) 자동 해설 시작을 보류한다.

### Audio 쪽에 남은 연결

2026-11-03 구현 커밋 `0dcae67` (`feat/web-auto-guide-audio`)의 Core 전달 내용이다.
Web은 발화 ID가 `null`이거나 생략된 `turn_start`를 수용하고 기존 `AudioReceiver`·WAV 재생 큐를 사용한다. 질문 턴의 발화 ID 대조는 유지한다.
녹음·질문 응답 전송 대기 중에는 자동 해설로 질문을 덮어쓰지 않으며, 질문의 서버 전송 종료·취소·오류 후에는 다음 자동 해설을 수용한다.
사용자 발화·취소·턴 오류에서 현재 수신 턴을 무효화해 늦은 WAV·종료·취소·오류를 무시한다. 자동 해설을 멈출 때 이전 질문의 발화 ID를 재사용하지 않는다.
같은 브랜치의 후속 변경은 위 계약대로 정상 재생 완료 통지를 연결했다. PR #60·#62가 포함된 main을 반영한 뒤 가짜 WS·재생 sink를 사용하는 Core 소켓 검사 30개를 포함한 Web 전체 테스트 170개와 TypeScript 검사·Vite 빌드를 통과했다. 실제 Core 자동 해설 송신·청취·작품 문맥 연결은 미검증이다.

Core 담당자가 연결할 내용:

- PR #60의 자동 해설 발급·작품별 제공 기록·`playback_end` 수신과 이 Web 변경을 연결해 검증한다. Web에 작품별 제공 플래그를 추가하지 않는다.
- 명시적 중단·재생 오류는 `playback_abort`로 구현했다(위 계약). 실제 Core·브라우저를 연결한 통합 검증은 남아 있다.
- 자동 해설을 사용자가 중단하는 별도 턴 기반 취소 요청은 두지 않았다. 중단은 `playback_abort(stopped)`로 알리고 Core가 생성 중이면 정리한다.
- 작품 문맥 버전·작품 전환 이벤트를 Web과 연결한다. 현재 Web 내부 버전은 0이다.

Audio 담당자의 후속 구현:

- 통합 클라이언트의 수신 상태 콜백을 `core.observeReceiverState(snapshot)`에 연결한다. 정상 재생 완료는 `playback_end`, 재생·수신 오류는 `playback_abort(error)`로 같은 호출에서 통지한다. 오류를 `playback_end`로 통지하지 않는다. 사용자 중단 버튼은 `core.notifyStopped(reason)`을 `cancel()`·`receiver.stop()` 전에 호출한다(오디오 실험실만 적용, 관람 화면에는 중단 버튼이 없다).
- 현재 `visit-lab.ts`는 `VisitSession`으로 마이크·VAD와 Core를 준비하며, `PlaybackQueue.onChange` → `receiver.observePlaybackState`, `onEvent` → `receiver.observePlaybackEvent`, `AudioReceiver.onChange` → `core.observeReceiverState`도 연결돼 있다. 첫 RECOGNIZED 수신 이후 최소 발화 조건을 충족한 음성을 Core에 전달한다.
- 사용자 질의의 `speech_start`와 로컬 즉시 중단은 이미 구현돼 있다.
- 실제 Core 자동 해설 수신·마지막 구절 재생 완료·끼어들기 후 질문 응답 전환을 함께 검증한다.

Core의 재생 결과 입력 이벤트는 `playback_end`(정상 완료)와 `playback_abort`(오류·명시적 중단)다. `playback_end`로 오류나 중단을 대신 알리지 않는다.
같은 작업의 PR이 열려 있다면 이 브랜치에서 이어서 구현하고, 먼저 병합됐다면 최신 `origin/main`의 후속 브랜치에서 연결한다.

## AIUI 안경 클라이언트

2026-11-29 기준이다. 안경 클라이언트는 Rokid AIUI 0.20 JS 런타임에서 Wi-Fi로 Core에 직접 연결하며 폰을 거치지 않는다.
Core wire 계약은 위 Web 계약과 같고 새 이벤트·필드는 없다. 아래 모듈은 PC 테스트만 통과했으며 안경 실기기 실행과 실제 Core 왕복은 미검증이다.

| 모듈 | 역할 | Web 대응 |
| --- | --- | --- |
| `modules/audio-input-js` | 안경테 탭 토글 질문 입력 | `playback/speech-input.ts`, VAD |
| `modules/core-session-js` | Core WebSocket 하나를 소유하고 수신 이벤트를 입력·출력으로 나눔 | `playback/core-socket.ts` |
| `modules/audio-output-js` | WAV 검사·리샘플·예약 재생, `playback_end`/`playback_abort` | `playback/receiver.ts`, `playback/queue.ts` |

입력에서 Web과 다른 점:

- VAD 대신 탭으로 경계를 정한다. 첫 탭은 로컬 출력 중단 → `speech_start` → 녹음 시작, 두 번째 탭은 녹음 정지·마지막 PCM 수신 → PCM binary 한 메시지 → `speech_end(byte_length)`다. 앞 여유·말끝 대기는 없다.
- 후보 발화(`candidate_*`)와 STT 미리 시작은 쓰지 않는다. Core에서 `candidate_input`·`early_stt`가 켜져 있어도 `speech_*` 경로와 충돌하지 않는다.
- 첫 탭부터 벽시계 15초 안에 두 번째 탭이 없으면 PCM 없이 `speech_misfire`로 닫고 마이크를 끈다. 자동 제출하지 않으며 Core 상한(480,000바이트)보다 먼저 끊긴다. 녹음 취소·녹음 오류·연결 교체도 미제출 발화만 같은 방식으로 닫는다.
- 녹음 중이거나 질문 응답을 기다리는 동안 자동 해설 `turn_start`를 무시하는 규칙은 Web과 같다.

출력에서 Web과 다른 점:

- 팀원 실측에서 24kHz `AudioContext` 생성이 실패해, 기본 Context의 실제 `sampleRate`(팀원 기기 44.1kHz)로 선형 보간 리샘플한 뒤 예약한다. Web은 24kHz Context에 그대로 예약한다.
- 예약 최대 3개, 첫 시작·버퍼 부족 후 30ms 여유, `turn_end` 개수와 마지막 정상 `ended`를 확인한 뒤의 `playback_end`, 사용자 중단 `playback_abort(stopped)`, 재생·수신 실패 `playback_abort(error)`, 끼어들기·Core 취소의 무통지는 Web과 같다.

연결:

- `core-session-js`가 `binaryType = "arraybuffer"`로 연결하고 `session.created`를 받은 연결만 입력·출력에 넘긴다. 자동 재연결은 하지 않으며 앱이 다시 연결한다.
- 재연결은 새 Core 세션이다. 세션 안의 대화 이력과 작품별 자동 해설 제공 기록(`auto_done`)도 새로 시작한다.
- 카메라 업로드(`POST /api/sessions/{session_id}/frames`)는 HTTP이며 세션 모듈의 `snapshot().sessionId`를 쓴다. 작품 문맥 버전은 Web과 같이 0이다.

[PR #131](https://github.com/Team-Emergency-Crop/glance-to-all/pull/131)에서 `apps/glasses`에 PCM/WAV 앱 폴더·탭·화면 상태·페이지 수명을 연결했다. 카메라와 실기기 왕복 검증은 별도다.
실험 결과 분석은 `tools/aiui-probe`를, Studio 가져오기·탭 연결 절차는 [AIUI Audio 시작](aiui-audio-start.md)을 따른다.

## 담당 파트와 남은 연결

| 파트 | 주고받을 것 |
| --- | --- |
| Core ↔ AIUI | Core 계약 변경 없음. 통합 앱 연결, 실제 Core 왕복·지연·실기기 청취 검증이 남아 있다. |
| Core ↔ Web | 무발화 턴 수용·정상 완료 `playback_end` 송신에 PR #60의 Core를 연결해 검증한다. 재생 오류·명시적 중단은 `playback_abort`로 연결했고 통합 검증은 남아 있다. 작품 문맥 버전은 후속 연결 대상이다. Web의 상한 폐기는 기존 `speech_misfire`로 연결했다. |
| Core ↔ RAG | 더미 문장을 `AsyncIterable[str]`의 누적되지 않는 `text_delta`로 바꾸고 작품 문맥·sources·UNKNOWN 처리와 취소를 연결한다. |
| Core ↔ Voice | 완성 PCM으로 STT 후 구절별 TTS를 연결한다. 공급자 호출 ID와 Core 턴 ID는 별개다. 빈 전사 후 생성은 막고 `VoiceError`는 공개 오류로 매핑한다. |
| Web ↔ 실기기 | AirPods 입력 장치·출력 경로, 마이크 사용 중 음질·첫음절·말끝·끼어들기 지연을 직접 확인한다. |

현재 구절 TTS는 완성 WAV를 반환한다. 공급자 PCM 스트리밍·Web 재정렬/재전송·자동 재연결은 구현하지 않았다.
RAG/작품 인식의 E2E 완료로 해석하지 않는다.

## 검증

Web 자동 검사와 한계는 [테스트 안내](../apps/web/tests/README.md), 실행 순서는 [수신·재생 README](../apps/web/src/playback/README.md)를 따른다.
2026-10-31 Chrome 자동 검사에서 실제 V5·AudioWorklet에 rec17 질문을 공급해 Core PR #6과 Gemini STT/TTS 왕복을 확인했다.
전사는 “이 작품에 대해서 설명해 주세요.”였고 WAV 3개 수신·재생 완료, 마이크 유지, 명시적 연결 종료 후 입력·출력 정리를 확인했다.
녹음 기반 합성 MediaStream을 사용했으므로 물리 마이크·AirPods 청취 검증과 구분한다. 로컬 결과는 `.runtime/core-audio-integration/normal.json`에 둔다.
실제 TTS 재생 중 새 VAD 발화로 로컬 중단·Core `barge_in` 취소, 미완료 입력의 `misfire` 취소도 확인했다.
rec19 평가용 구간으로 15초 상한을 발생시켜 PCM 제출 없이 `speech_misfire`를 보내고 마이크 입력을 유지했다. 해당 결과는 같은 폴더의 `interrupt.json`, `cap.json`에 둔다.
자동 검사는 headless Chrome의 자동 재생 허용 플래그를 사용했다. 일반 Chrome의 재생 정책과 AirPods 실기기 청취는 별도 확인한다.

2026-11-01 관람 시작 변경은 Web 자동 테스트 108개·빌드를 통과했다.
별도 headless Chrome에서 가짜 Core·마이크 장치와 실제 AudioContext·V5·AudioWorklet으로 한 번의 시작·종료,
권한 대기 중 취소·늦은 입력 해제, 권한 거부·Core 실패 후 재시작, 합성 탭 숨김/복귀와 단독 마이크·Mock 전환을 확인했다.
이 검사는 자동 재생 허용 우회 플래그를 쓰지 않았으며 실제 권한 창·Core/Gemini·TTS 출력·실기기를 검증한 것은 아니다.
로컬 결과는 `.runtime/visit-start/results.json`에 둔다.

2026-11-02 입력 복구 변경은 Web 자동 테스트 121개·TypeScript 검사·빌드를 통과했다.
VisitSession·CoreAudioSocket·AudioReceiver 결합 검사에서 제출한 응답과 큐 보존, 같은 세션의 입력 복구·다음 질문을 확인했다.
별도 Chrome 검사에서 실제 V5·AudioWorklet의 합성 프레임 적체 오류를 발생시켜 입력만 정리하고 Core 세션을 유지함을 확인했다.
복구 권한 거부·재시도·실제 VAD 재준비, 합성 장치 mute, 권한 대기 중 관람 종료와 늦은 입력 해제,
Core 오류·합성 탭 숨김 시 전체 종료도 확인했다. 결과는 `.runtime/input-recovery/results.json`이다.
Core는 가짜 WebSocket이며 실제 Core/Gemini·TTS 청취·물리 마이크·이어폰·모바일 검증을 대신하지 않는다.
