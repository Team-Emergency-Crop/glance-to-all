# 해설 보류·복귀 실험과 Core 연결

Web 관람 화면은 `candidate_*`로 해설을 보류하고 Core 결과에 따라 재개·취소한다. Core는 빈 전사를 `ignore`, 비어 있지 않은 전사를 `request`로 처리한다. 내용·문맥 기반 요청 의도 분류와 동행인에게 하는 말의 구분은 구현하지 않았다. 오디오 실험실의 수동 판별 모의 실험은 별도 경로다.

## 오디오 실험실의 수동 판별

- `/audio-lab.html`의 **마이크 단독 실험**에서 최소 발화 400 / 200 / 100ms(초기 선택 200ms), 말끝 대기 1,400 / 1,000 / 700ms를 선택한다. 종료 후 다시 시작하면 적용하며 선택값을 시작 로그에 남긴다. 관람 시작·통합 화면·파일 분석은 기존 최소 발화 400ms·말끝 대기 1,400ms를 유지한다. 최소 발화를 낮췄을 때 짧은 요청 누락과 잡음에 의한 중단을 함께 비교한다.
- **해설 보류·복귀 · 판별 모의 실험**을 켜면 최소 발화 확인 시 출력 전용 AudioContext를 일시정지한다. 입력 마이크는 유지하고, 받은 WAV·현재 재생 위치·미래 예약을 보존한다. 추가 WAV도 기존 256개·32MiB 제한 안에서 받는다.
- 발화 종료 후 **요청 X · 해설 이어 듣기**를 선택하면 같은 턴을 같은 위치부터 재개한다. Core에는 발화 이벤트나 PCM을 보내지 않는다.
- **요청 O · 해설 취소**를 선택하면 보존한 해설을 폐기한다. Core 연결 중이면 기존 `speech_start` → 전체 PCM → `speech_end`를 이때 전송한다. Core가 없으면 로컬 모의 해설만 중단한다.
- 판별 ID를 대조해 이전 선택을 무시한다. 취소·다른 턴·문맥 변경·연결 종료·출력 오류가 발생하면 보류한 판별을 폐기한다. 상한 폐기 입력은 요청 O로 제출할 수 없고, 사용자가 이어 듣기 또는 중단을 선택한다.
- 판별 대기 중 EOF가 와도 정상 재생 완료를 통지하지 않는다. 요청 X로 재개한 뒤 실제 완료 조건을 충족할 때만 기존 `playback_end`를 보낸다.

수동 판별을 기다린 시간은 재생 지표에 포함될 수 있다. 이 실험의 대기 시간을 실제 의도 모델의 지연으로 해석하거나 기존 자동 경로의 속도와 직접 비교하지 않는다.

`SpeechInput`이 두 화면의 발화 시작·종료·폐기를 연결한다. 모의 실험을 끈 오디오 실험실은 기존 즉시 취소 경로를 사용한다. 수동 판별 모의 실험 자체는 새 WebSocket 이벤트를 보내지 않는다. 통합 관람 화면은 아래 후보 입력 경로를 사용한다.

## 후보 입력과 자동 제공 정책

현재 `speech_start`는 자동 해설을 즉시 `auto_done`에 넣고 기존 턴을 취소한다. 이 이벤트를 먼저 보낸 뒤 판별 결과에 따라 되돌리는 방식으로 구현하면 안 된다.

```text
발화 후보 → 최소 발화 확인 → Web 출력 보류, 판별용 입력 수집
  → 발화 종료 → Core STT → 빈 전사인지 판별
      요청: 기존 해설 확정 취소·제공 처리 → 사용자 턴 생성 → 기존 전사로 RAG/TTS
      무시: 기존 해설 턴 유지·제공 처리 변경 없음 → Web 이어 듣기
      오류/불확실: 요청 없음으로 단정하지 않고 별도 결과 전달
```

비어 있지 않은 전사는 물음표나 고정 질문 목록과 관계없이 요청으로 처리한다. 재설명·중단 같은 내용도 전사를 RAG에 전달하며, 별도 명령 분류기는 없다. 실제 전체 청취 완료와 오류 아닌 중단에 의한 제공 처리는 계속 구분한다. `auto_done`은 Core만 관리하며 Web에 작품별 O 플래그를 추가하지 않는다.

Core의 후보 입력은 다음 경계를 지킨다.

1. **입력 수명**: 기존 해설 턴을 취소하지 않고 최대 15초의 16kHz mono PCM16을 받는다. 후보 ID·보류 턴·작품 문맥을 연결하며 최신 후보만 유효하다.
2. **전사 재사용**: 빈 전사는 기존 턴을 유지하고, 비어 있지 않은 전사는 새 질문 턴에 재사용한다. Web은 같은 입력을 `speech_start`로 다시 제출하지 않는다.
3. **확정 시점**: `request`일 때 기존 해설을 취소·제공 처리하고 새 턴을 발급한다. 현재는 빈 전사 여부만으로 판정하며, 내용 기반 의도 분류·중단 명령 전용 처리는 없다.
4. **교체·오류**: 작품·세션·턴 교체와 입력 취소는 진행 중 후보를 무효화한다. STT 실패·시간 초과는 `error`로 전달하며 무시 판정과 구분한다.

출력만 보류하는 동안 서버의 기존 RAG/TTS는 계속 진행할 수 있다. Web은 용량 상한을 넘으면 오류로 종료하므로 이 실험이 무제한 음성 보관을 제공하는 것은 아니다. 판별 대기 동안의 추가 생성 비용도 실측한다.

## Core 후보 입력

Core가 후보 발화를 처리한다. Web은 통합 관람 화면(`/visit-lab.html`)만 연결했다(아래 절). 오디오 실험실의 수동 판별 실험은 이 경로를 쓰지 않는다.

- `session.created`의 `capabilities.candidate_input`이 true일 때만 `candidate_*`를 처리한다. `CANDIDATE_INPUT_ENABLED=0`으로 끄면 false로 알리고 기존처럼 `UNSUPPORTED_EVENT`로 거절한다.
- `candidate_start`는 해설 턴을 취소하지 않는다. 새 후보가 시작되면 이전 후보(판별 중 포함)의 결과는 버려진다. 오디오는 기존 15초 상한 안에서 여러 binary 프레임으로 나누어 보내도 누적한다.
- `candidate_end`: Core가 STT를 1회 실행한다(시간 초과 2초, `CANDIDATE_STT_TIMEOUT_S`).
  - 빈 전사 → `candidate_result(ignore)`만 보낸다. 대화 이력·`auto_done`·턴 기록은 바뀌지 않는다.
  - 전사 있음 → `candidate_result(request)` → (보류 턴이 진행 중이면) `turn_cancel(barge_in)` → `turn_start(trigger=user_speech, client_utterance_id=후보 ID)` → `transcript` … 순서. 같은 전사를 쓰므로 Web은 `speech_start`·PCM을 다시 보내지 않는다.
  - 실패 → `candidate_result(error)`, `reason`에 코드(`RATE_LIMIT`, `CANDIDATE_STT_TIMEOUT`, `INTERNAL_ERROR`, `AUDIO_LENGTH_MISMATCH`, `AUDIO_FORMAT_MISMATCH`, `CANDIDATE_TOO_LONG`, `VOICE_NOT_CONFIGURED`, `CANDIDATE_MISMATCH`, `CANDIDATE_INVALIDATED`). 해설 턴은 그대로다. `uncertain`은 아직 보내지 않는다.
- STT 제한 시간은 `CANDIDATE_STT_TIMEOUT_S`로 조정한다(초, 기본 2.0).
- STT 미리 시작(선택, 기본 꺼짐): `CANDIDATE_EARLY_STT_ENABLED=1`이면 `capabilities.early_stt: true`를 알리고, Web이 보낸 `candidate_draft { client_utterance_id, byte_length }`로 그 시점까지의 PCM을 먼저 전사한다(새 draft는 이전 draft를 취소·대체). `candidate_end`의 길이가 최신 draft와 같으면 전사를 재사용하고 다르면 폐기 후 재인식, draft 실패는 `candidate_end`에서 1회 재시도한다. 꺼져 있으면 draft는 무시한다. 상세·기록 필드(`stt_wait_ms`, `stt_drafts`, `stt_drafts_wasted`)는 [오디오–Core 연동](audio-core-handoff.md#stt-지연-단축-측정).
- 작품 변경·보류 턴 교체·`candidate_cancel`·연결 종료는 후보를 폐기한다. 폐기된 판별의 늦은 결과는 `CANDIDATE_INVALIDATED`로 알리고 새 턴을 만들지 않는다.
- 후보 결과마다 `candidate_result session_id=… candidate_id=… decision=… stt_ms=… audio_bytes=… error=…` 로그 1줄을 남긴다.

## Web 연결 현황 (visit-lab)

- `session.created.capabilities.candidate_input === true`일 때만 후보 경로를 쓴다. 없거나 false면 기존 즉시 취소 경로다.
- 재생 중인 해설이 있을 때 발화가 확정되면 `SpeechInput.start(true)`로 출력을 보류하고 `candidate_start(held_turn_id)` → PCM 1메시지 → `candidate_end`를 보낸다. Core가 `early_stt`를 알리면 0.5초 침묵에서 그때까지의 PCM → `candidate_draft`를 먼저 보내고, 종료 때는 남은 PCM만(다시 말하지 않았으면 보내지 않음) 보낸다. 재생 중인 해설이 없으면 후보 없이 기존 질문 경로를 쓴다.
- `ignore`·`error`·`uncertain`·6초 무응답은 해설을 재개한다(무응답은 `candidate_cancel`도 보냄). `request`는 `speech_start`·PCM을 다시 보내지 않고 Core의 `turn_cancel` → `turn_start(client_utterance_id=후보 ID)` → `transcript`를 기존 처리 코드로 받는다.
- 인식된 작품이 다른 작품으로 바뀌거나 연결이 끊기거나 관람을 끝내면 후보를 `candidate_cancel`로 정리하고 남은 보류를 푼다.
- 구현: `apps/web/src/candidate-input.ts`(판단 로직, DOM 없음), `core-socket.ts`(capability·`candidate_*` 송수신).

## 후보 입력 계약

아래 계약은 `apps/core/src/glance_core/api/events.py`와 Core·Web 생산자·소비자에 연결돼 있다. 상세 필드는 [WebSocket 계약](../contracts/client-events/README.md)을 따른다.

| 방향 | 필요한 의미 |
| --- | --- |
| Core → Web, 세션 준비 | 판별용 입력 지원 여부를 알려 기존 Core와 구분 |
| Web → Core, 후보 입력 시작 | 후보 발화 ID, 보류한 해설 턴 ID. 세션은 기존 WS 소유, 작품 문맥 검증은 Core 소유 |
| Web → Core, PCM·후보 종료 | 기존 입력 포맷·15초 상한, 후보 ID·바이트 수 대조. 현재 확정 질문 입력과 구분 |
| Core → Web, 판별 결과 | 후보 ID·보류 대상 턴 ID·결과(request/ignore/error/uncertain), 오류 시 사유. 기존 이벤트 봉투·순서 사용 |
| Core → Web, 요청 확정 | 기존 해설의 `turn_cancel`과 사용자 `turn_start`. 후보 ID와 연결하고 기존 전사 재사용 |

Core가 이미 판별용 PCM과 전사를 갖고 있는 실제 연결에서는 수동 실험의 `SpeechInput.resolve(..., true)`처럼 기존 `speech_start`·PCM을 다시 보내면 안 된다. Web은 Core가 확정한 턴에 연결해 이중 STT·중복 턴을 막는다. `ignore` 결과는 후보·기존 턴·문맥이 모두 현재와 일치할 때만 재개한다.

Web은 Core capability를 확인해 후보 입력을 사용한다. 미지원 Core에는 기존 즉시 취소 경로를 사용한다. 실험 체크박스는 내용 기반 자동 의도 판별을 제공한다는 표시가 아니다.

## 서버 없이 시험하기

1. `npm.cmd --prefix apps/web run dev`로 로컬 Web을 실행한다. 휴대폰에서는 신뢰되는 HTTPS 주소로 접근한다.
2. 모의 수신에 충분히 긴 해설 WAV를 선택한다. 판별 모의 실험을 켜고 마이크 말끝 대기를 선택한다.
3. **마이크 시작 → 모의 수신 시작** 순서로 실행하고 발화한다. 요청 X에서 이어 듣기, 요청 O에서 중단을 확인한다. 기본 확인음은 짧으므로 위치 보존을 듣기에는 긴 WAV가 적합하다.
4. 보류 중 수신 실험 중단·탭 숨김·다른 모의 턴으로 전환한 뒤 이전 해설이 되살아나지 않는지 확인한다.

정적 HTTPS 제공에는 `npm.cmd --prefix apps/web run build`의 `apps/web/dist` 전체가 필요하다. `/vad/`·`/assets/`를 루트에서 제공하는 별도 실험용 도메인을 사용하면 Core·Vision·RAG 없이 실행할 수 있다. 저장소에는 브랜치용 실험 도메인·배포 경로가 없으며, 서버에 수동으로 마련된 환경 유무는 인프라 담당자가 확인해야 한다.

2026-11-11 수동 판별 실험은 Web 테스트 260개와 TypeScript·Vite 빌드를 통과했다. Chrome의 실제 Web Audio와 모의 VAD 판정으로 최소 발화 200/100ms 선택값 전달·출력 시계 보류·마이크 유지·동일 음성 재개·요청 O 중단·Core 요청 0건 및 390px 화면을 확인했다. 실제 ONNX 판별·물리 마이크·휴대폰·Bluetooth·Core 의도 판별의 검증 결과는 아니다.
