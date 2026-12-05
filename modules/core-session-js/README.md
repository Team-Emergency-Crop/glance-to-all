# AIUI Core 세션·수신 분기

AIUI STT·기존 Core TTS 연결은 `aiui-voice-client.js`가 입력·세션·출력을 조합한다.
`turn-metrics.js`는 같은 세션·턴·발화의 소요 시간을 모은다. 사용법은 [안경 앱 안내](../../apps/glasses/README.md)에 있다.

AIUI 앱의 **Core WebSocket 하나**를 소유하고, 받은 이벤트를 [입력](../audio-input-js/README.md)·[출력](../audio-output-js/README.md) 모듈에 나눠 준다. 규칙은 Web `apps/web/src/playback/core-socket.ts`의 수신 분기를 그대로 옮겼다. Core wire 계약은 바꾸지 않았다. 새 패키지 의존성은 없다.

## 하는 일

- 연결: `binaryType = 'arraybuffer'`. `session.created`를 15초 안에 받지 못하면 실패. 받은 뒤에만 `getConnection()`이 `{socket, sessionId}`를 준다.
- 봉투 검사: 다른 `session_id` 무시, `seq`는 증가할 때만 처리하고 정수가 아니면 연결 실패.
- `turn_start`
  - `user_speech`는 `client_utterance_id`가 현재 질문 ID와 같고 폐기되지 않았을 때만 받는다.
  - `auto_commentary`(ID 없음)는 질문을 녹음 중이거나 답을 기다리는 동안 무시한다.
  - 받은 턴만 `output.activate`. 작품 문맥 버전은 Web처럼 0이다.
- `transcript`·`turn_end`·`turn_cancel`: 현재 턴만 처리. `turn_end` 뒤에는 질문을 닫아 다음 자동 해설을 허용한다.
- Core `error`: 현재 턴이나 현재 질문에 해당할 때만 출력을 멈추고 `onError`. 연결은 유지한다.
- 바이너리: 다른 실행 환경의 버퍼나 TypedArray도 ArrayBuffer로 바꿔 `output.receive`에 넘긴다. 현재 턴이 아니면 출력이 거부한다.
- 규약 위반(잘못된 JSON·seq·알 수 없는 이벤트·바이너리 형식): Web과 같이 연결을 닫고 입력·출력을 정리한다. 다시 `connect()`하면 새 세션이다.
- `candidate_result`는 버튼 경로에서 후보를 보내지 않으므로 무시한다.

## 연결

```js
import { createCoreSession } from '../../lib/core-session.js';
import { createCoreAudioOutput } from '../../lib/core-audio-output.js';
import { createButtonSpeechInput } from '../../lib/button-speech-input.js';

let session;
const output = createCoreAudioOutput({
  sendEvent: (event, ref) => session.sendEvent(event, ref),
  onChange: state => renderOutput(state),
});
session = createCoreSession({
  url: `ws://${HOST}/ws/session`, output,
  onChange: state => renderSession(state),
  onTranscript: text => showTranscript(text),
  onError: message => showError(message),
});
const input = createButtonSpeechInput({
  recorder: wx.media.getRecorderManager(),
  getConnection: session.getConnection,
  stopPlayback: session.beginUtterance,
  createUtteranceId: createUuid,
  onChange: state => { session.observeInput(state); renderInput(state); },
});
session.attachInput(input);
session.connect();
// 관람 시작 동작에서: await output.prepare();
```

| 접점 | 하는 일 |
| --- | --- |
| `getConnection()` | 입력 모듈용. 준비된 연결만 반환 |
| `beginUtterance(id)` | 입력의 `stopPlayback`. 출력을 조용히 멈추고 새 질문 ID를 기록. 아무것도 보내지 않는다 |
| `observeInput(state)` | 입력 상태를 모두 넘긴다. 제출되면 답 대기, 폐기되면 자동 해설을 다시 허용 |
| `sendEvent(event, ref)` | 출력의 `playback_end`/`playback_abort` 송신. 원래 세션에만 동기로 보낸다. 실패하면 false를 돌려주고 연결을 교체한다 |
| `connect()` / `disconnect()` / `dispose()` | 재연결은 `connect()`를 다시 호출. 끊기면 입력은 취소, 출력은 정리된다 |
| `snapshot()` | `state`(idle/connecting/ready/error/disposed), `sessionId`, `turnId`, `utterance`, `capabilities`, `error` |

재연결 정책(자동 재시도 간격 등)과 화면 문구는 앱이 정한다. 이 모듈은 자동으로 다시 연결하지 않는다. Vision 프레임 업로드(`POST /api/sessions/{session_id}/frames`)는 HTTP이므로 세션 모듈을 거치지 않고 `snapshot().sessionId`를 쓴다. 업로드는 `frame-uploader.js`, 촬영 간격은 `frame-capture-loop.js`가 맡으며 카메라 함수는 앱이 주입한다. 재연결하면 세션 ID가 바뀐다.

## 검증

```sh
node --test modules/core-session-js/tests/*.test.js
```

가짜 소켓과 실제 입력·출력 모듈로 질문 왕복, 세션·seq 필터, 오래된·폐기된 질문, 자동 해설 수용, 끼어들기, 턴 취소, Core 오류, 규약 위반 뒤 재연결, 완료 통지 실패, 바이너리 정규화를 확인한다. 2026-11-29에는 팀원 흉내 서버(`probe-server/server.mjs`)에 Node 내장 WebSocket으로 접속해 질문 1회(PCM 32,000바이트 → WAV 3개 → `playback_end`)와 자동 해설 중 질문 탭(로컬 중단 → `speech_start`)을 확인했다. 실제 Core·안경 실행은 하지 않았다.
