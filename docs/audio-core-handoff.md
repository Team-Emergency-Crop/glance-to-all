# 오디오–Core 연동

2026-10-31, Web은 [Core PR #6](https://github.com/Team-Emergency-Crop/glance-to-all/pull/6)의 `/ws/session`에 맞춰 연결한다.
검증 대상 Core는 `9ce972c`이며, 미병합 코드의 실행은 `.runtime/core-voice-ws-qa` worktree로 분리한다.
Core가 세션·턴·취소를 소유하며 Web은 VAD 입력과 수신 WAV를 기존 재생 큐에 연결한다.

## 관람 시작의 Web 준비

2026-11-01, 오디오 실험실의 실제 Core 경로는 **관람 시작** 한 번으로 Core·마이크·VAD를 준비한다.
`VisitSession`은 최초 클릭에서 기존 MicrophoneSession의 AudioContext 활성화를 시작하고,
Core 세션과 마이크가 모두 준비된 뒤 같은 stream/context로 VadSession을 시작한다. VAD 시작까지 끝나야 입력 준비 완료다.
마이크 버튼은 Core 없는 단독 실험용으로 유지하며 관람 중에는 잠근다.

관람 종료·준비 실패·입력/연결 중단·탭 숨김·실험 전환은 입력·감지·출력과 연결을 정리한다.
정리 중 중복 시작을 막고 권한·모델의 늦은 결과를 적용하지 않으며, 탭 복귀 뒤에도 명시적 재시작이 필요하다.
서버의 턴별 음성 오류는 표시하고 다음 질문을 기다리는 기존 동작을 유지한다.

이 준비 완료는 작품 확정·관측 후 자동 해설이나 실제 응답 재생 허용을 뜻하지 않는다.
Web 준비 상태의 Core 통지, 작품 미확정 시 질문 처리, 작품/문맥·발화 없는 자동 해설 턴의 수용 조건은 합의 후 연결한다.
이번 변경은 새 WebSocket 이벤트나 Core 상태 정책을 추가하지 않는다.

## 현재 입력 계약

| 단계 | Web이 보내는 내용 |
| --- | --- |
| 발화 시작 | `{ type: "speech_start", client_utterance_id }`. Web이 발화 UUID를 만들고 로컬 출력을 먼저 중단한다. |
| 정상 완료 음성 | 16,000Hz·mono·PCM16 little-endian raw binary 한 메시지. WAV 헤더 없이 패딩 포함 최대 480,000바이트다. |
| 발화 종료 | `{ type: "speech_end", client_utterance_id, byte_length }`. binary를 보낸 다음 실제 바이트 수로 보낸다. |
| 오탐·15초 상한 폐기 | `{ type: "speech_misfire", client_utterance_id }`. PCM·정상 종료는 보내지 않는다. 상한 뒤 마이크·VAD는 유지한다. |
| 진행 중 마이크 종료 | 미제출 입력만 같은 `speech_misfire`로 닫는다. 이미 제출한 응답은 받을 수 있다. |
| 응답 중단·재생 오류 | 같은 발화 ID의 `speech_misfire`로 활성 턴을 취소하고 로컬 큐를 비운다. |

입력 이벤트에 별도 `session_id`나 포맷 필드를 추가하지 않는다. Core 모델은 추가 필드를 거절한다.
STT는 발화 종료 후 단발 호출이며 발화 중 PCM 청크 전송은 구현하지 않았다.
Voice의 `AudioPayload`는 Core가 검증한 raw PCM을 받으며 입력 레이트를 TTS 출력에 맞춰 바꾸지 않는다.

## 출력과 식별자

- `session.created`는 기존 flat JSON이며 Core가 세션 ID를 발급한다. 연결 준비는 최대 15초 기다린다.
- `turn_start`, `transcript`, `turn_end`, `turn_cancel`, `error`는 `{ event_id, seq, session_id, type, ts, payload }` 봉투다.
- `turn_start.payload`는 Core가 발급한 UUID 문자열 `turn_id`와 Web의 `client_utterance_id`다. 최신 발화의 턴만 활성화한다.
- `seq`는 제어 이벤트 순서다. WAV 순서 `chunk_seq`와 구분하며 이전 세션·발화·턴 결과는 버린다.

출력 한 메시지는 **`[4B unsigned big-endian JSON 길이][UTF-8 JSON 헤더][완성 WAV]`**다.
JSON 헤더는 `session_id`, `turn_id`, `chunk_seq`, `mime_type`, `sample_rate_hz`, `sample_count`, `duration_ms`를 담는다.
`core-socket.ts`가 헤더 길이·타입·메타데이터·PCM16 mono WAV 내용과 바이트 범위를 검사한다.
출력 레이트는 헤더와 WAV에 선언된 값을 유지하며 입력의 16kHz로 다시 변환하지 않는다.

현재 `chunk_seq`는 턴별 완성 WAV 번호 0, 1, 2, …이고 `turn_end.total_chunks`는 그 WAV 개수다.
완성 Blob 한 개씩 `AudioReceiver.receive`에 넣고 재생을 요청한다. 중복은 무시하고 번호 누락·용량 초과는 턴을 취소한다.
`turn_end`는 **서버 전송 종료**다. 개수를 대조한 뒤 마지막 `ended`까지 확인해야 Web에서 재생 완료다.
빈 전사는 오디오 없이 `total_chunks: 0`으로 끝난다. 서버로 재생 완료를 통지하는 이벤트는 아직 없다.

Core PR #6은 `artwork_context_version`을 보내지 않으므로 더미 음성 왕복에만 Web 내부 버전 0을 쓴다.
작품 인식·RAG·무발화 자동 해설 연결 전에 Core의 문맥 버전과 턴 수용 조건을 맞춰야 한다.
같은 작품으로 돌아와도 증가하는 문맥 버전과 `artwork_id`는 후속 통합 대상이다.

## 취소와 오류

새 `speech_start`에서 Core는 이전 턴을 취소하고 `turn_cancel(reason: barge_in)`을 보낸다.
오탐·상한은 `speech_misfire`로 닫으며 Core의 취소 사유는 현재 `misfire`다. 이전 응답을 되살리지 않는다.
Web은 Core 취소 응답을 기다리지 않고 로컬 출력을 먼저 멈춘다. 이전 턴의 늦은 음성·전사·종료·취소·오류가 새 턴을 건드리지 않게 한다.

Core의 입력 오류는 `client_utterance_id`·`turn_id`로 연결한다. `VOICE_NOT_CONFIGURED`, STT/TTS 오류 등을 표시하며 자동 재시도하지 않는다.
서버 턴 오류 후에는 다음 질문을 받을 수 있다. 연결 종료·잘못된 프레임에서는 입력·출력을 정리하고 사용자의 재연결을 기다린다.
탭 숨김·페이지 이탈·HMR·로컬 파일 분석·모의 실험·녹음 다시 듣기로 전환해도 실제 연결을 정리한다.
`main.ts`의 개발용 ping 화면은 binary를 JSON으로 해석하지 않고 크기만 표시한다. 음성 재생은 오디오 실험실을 쓴다.

입력 15초, 출력 WAV당 10MiB, Web 현재·대기 합계 20개·32MiB는 서로 다른 제한이다.
Web의 검사만으로 서버 WS의 수신 전 최대 메시지 크기를 보장하지 않는다. Core 배포 실행에서 별도로 정한다.

## 담당 파트와 남은 연결

| 파트 | 주고받을 것 |
| --- | --- |
| Core ↔ Web | 위 이벤트·binary 계약, 작품 문맥 버전, 자동 해설 턴, 재생 완료 통지가 필요한지 확정한다. Web의 상한 폐기는 기존 `speech_misfire`로 연결했다. |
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
