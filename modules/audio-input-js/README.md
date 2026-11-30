# AIUI 버튼 질문 입력

AIUI 기본 STT 입력은 `recognition-input.js`로 제공한다. `speech_start → question_text` 계약과
기존 PCM 입력의 비교 실행·성능 수집은 [안경 앱 안내](../../apps/glasses/README.md)를 따른다.
아래는 기존 PCM 버튼 입력의 사용법이다.

첫 탭으로 녹음을 시작하고 두 번째 탭으로 제출하는 **순수 JS 입력 모듈**이다. VAD·DOM·Android·ONNX·추가 패키지 없이 동작하며, AIUI `RecorderManager`와 앱의 공용 Core 연결을 주입한다. 기존 Web·Kotlin 모듈을 대체하거나 수정하지 않는다.

현재 구현은 입력 수명·PCM 버퍼·기존 Core 입력 송신까지다. 답변용 [JS 출력 모듈](../audio-output-js/README.md)도 준비되어 있다. AIUI 앱/화면과 공용 연결에 두 모듈을 연결하는 작업은 남아 있다. PC 테스트 통과가 안경 실행 완료를 뜻하지 않는다.

## 확인과 실행

저장소 루트에서 `.node-version`에 맞는 Node로 실행한다. 의존성 설치는 필요 없다.

```sh
node --test modules/audio-input-js/tests/*.test.js
```

`button-speech-input.js`는 ESM이다. 팀원 AIUI 프로젝트의 JS 소스에 파일을 넣고 상대 경로로 import한다. 현재 저장소에 AIUI 앱 뼈대가 없으므로 앱이나 `.ink` 파일을 추측해서 생성하지 않았다.

## 연결 예시

아래 `getCoreConnection`, `receiver`, `renderInputState`, `canAskQuestion`은 **통합부가 제공할 접점**이다. 현재 Android 또는 Web 객체에 같은 이름의 API가 이미 있다는 뜻은 아니다.

```js
import { createButtonSpeechInput } from './button-speech-input.js';
import wx from 'wx'; // AIUI 페이지의 <script setup>에서 사용

const input = createButtonSpeechInput({
  recorder: wx.media.getRecorderManager(),
  getConnection: getCoreConnection,
  createUtteranceId: () => crypto.randomUUID(),
  stopPlayback: id => receiver.speechStart(id),
  onChange: state => renderInputState(state),
});

async function onQuestionTap() {
  const state = input.snapshot().state;
  if (state === 'idle' && canAskQuestion()) await input.start();
  else if (state === 'starting' || state === 'recording') input.submit();
}

function onCancelInput() { input.cancel(); }
function onCoreDisconnected() { input.disconnect(); }
function onPageUnload() { input.dispose(); }
```

팀원의 실제 `onKeyDown`/화면 버튼 이벤트를 `onQuestionTap`에 연결한다. 물리 key-up 지원은 전제하지 않는다. 길게 눌러 반복되는 이벤트는 앱에서 걸러낸다. `onHide`·관람 종료·작품 문맥 무효화 시 정책에 따라 `cancel` 또는 `dispose`를 호출한다. 재연결/세션 교체 때도 이전 입력을 취소한다.

| 접점 | 요구 사항 |
| --- | --- |
| `recorder` | `start/stop` Promise와 `onFrameRecorded/onStop/onError` 제공. `onInterruptionBegin`은 있으면 등록하고 없으면 건너뛴다(팀원 실기기 검증 코드에 없음). 없을 때 외부 요인으로 녹음이 끊기면 `onError`나 15초 제한으로 닫힌다. 모듈이 이 콜백들을 소유하므로 동일 RecorderManager를 다른 녹음 경로와 동시에 쓰지 않는다 |
| `getConnection()` | 검증한 `session.created`를 받은 연결만 `{socket, sessionId}`로 반환. 연결 중·끊김은 null. socket은 WebSocket의 `readyState/send`를 제공. `bufferedAmount`가 숫자로 있으면 상한 검사에 쓰고, 없으면 검사를 건너뛴다(AIUI 제공 여부 미확인). 재접속 세대마다 새 socket/세션 사용 |
| `stopPlayback(id)` | 동기적으로 출력·대기 큐를 중단 요청하고 최신 발화 ID를 수신 상태에 반영. 이후 이전 턴 음성을 거부한다. **이 콜백에서 speech_start나 playback_abort를 추가 송신하지 않는다** |
| `createUtteranceId()` | 새 UUID 문자열. AIUI에서 crypto.randomUUID 사용 가능 여부는 팀원 소스에서 확인하고, 불가능하면 기존 UUID 생성기를 주입 |
| `onChange(state)` | UI/기록용. PCM 자체는 전달하지 않음. UI 예외가 녹음 정리를 막지는 않음 |
| `canAskQuestion()` | 앱의 준비·작품 문맥·질문 허용 조건. UNKNOWN 해설 제한이나 관람 정책을 우회하지 않음 |

공용 연결의 JSON·seq·session 수신 검사는 [세션 모듈](../core-session-js/README.md)이 맡는다. 별도 WebSocket을 만들지 않으며 `socket.onmessage`도 덮어쓰지 않는다. 기존 Web의 `CoreAudioSocket.speechStart()`를 함께 호출하면 중복 발화가 생기므로 이 예시의 송신부와 병용하지 않는다.

## 처리 순서와 API

```text
첫 탭 → 로컬 출력 중단/최신 발화 ID 반영 → speech_start → recorder.start
      → PCM을 복사해 모음
두 번째 탭 → recorder.stop 요청 → 잔여 PCM → onStop + stop Promise 완료
           → raw PCM 한 binary 메시지 → 같은 ID의 speech_end
```

- `start(): Promise<boolean>`: 준비된 Core 연결에서 입력을 시작한다. 중복 시작·정리 중·dispose 후는 false. 준비 중 두 번째 탭은 시작 완료 후 종료로 연결한다.
- `submit(): boolean`: 종료 후 제출을 요청한다. 녹음 종료 Promise만으로 보내지 않고 `onStop`도 기다린다. true는 요청 수락이며 실제 제출 성공은 snapshot의 outcome으로 확인한다.
- `cancel()/disconnect(): boolean`: 미제출 입력을 폐기하고 가능하면 원래 연결로 `speech_misfire`를 한 번 보낸다. 이미 제출한 응답을 취소하거나 공용 연결을 닫지는 않는다.
- `dispose()`: 위 정리와 함께 이 모듈 인스턴스의 재시작을 금지한다.
- `snapshot()`: `state`, `utteranceId`, `byteLength`, `outcome`, `error`. 상태는 idle/starting/recording/stopping/blocked/disposed. 종료 outcome은 submitted/discarded이며 다음 시작 전까지 남는다. submitted는 로컬 송신 완료로, 서버의 접수 ACK가 아니다.

Core 입력은 **실제로 확인한 16kHz mono PCM16LE**여야 한다. 모듈은 이 형식으로 요청하지만 PCM만으로 실제 샘플레이트·채널·엔디언을 자동 판별하지 않는다. SDK 청크는 가변 길이·홀수 경계를 허용하고, 최종 전체 길이가 양수·짝수인지 확인한다. PCM은 480,000바이트를 넘기면 전체를 폐기한다.

첫 탭부터 15초의 벽시계 제한도 둔다. 시작 지연·종료 대기를 포함한 보수적인 입력 제한이며 15초 전체를 반드시 녹음한다는 뜻은 아니다. 사용자가 종료를 누르지 않거나 PCM이 오지 않아도 서버 입력을 닫고 정리를 요청한다. 상한에서 자동으로 잘라 제출하지 않는다.

start/stop이 영원히 끝나지 않거나, 정상 시작 후 onStop이 오지 않으면 정리 완료를 확인할 수 없어 재시작을 막는다. stop 거절은 blocked다. 실제 자원을 정리한 뒤 모듈을 새로 생성한다. 단순 타이머 경과를 자원 해제로 간주하지 않는다. misfire 송신 실패는 같은 Core 연결의 재시작도 막으며 재연결이 필요하다.

## 붙인 뒤 남는 작업

| 위치 | 연결/확인할 내용 |
| --- | --- |
| AIUI 앱 | 모듈 import, 실제 탭 이벤트, 녹음 준비/정리 UI, 권한·페이지 수명. 녹음 중 표시가 뜬 뒤 말하도록 안내 |
| 공용 Core 클라이언트 | 검증된 connection 제공, 연결 상실/교체 통지, 최신 발화·턴 매핑. 수신 구현 참고: `apps/web/src/playback/core-socket.ts`, `receiver.ts` |
| 출력 드라이버 | `modules/audio-output-js`를 공용 수신 분기에 연결. 입력 stopPlayback은 출력 stop과 최신 발화 ID 갱신을 수행. 기본 Context 리샘플·취소·보류·완료 로직은 구현됐으며 실기기 확인 필요 |
| 실제 재생 통지 | 정상 최종 재생만 playback_end. 명시적 출력 중단/재생 오류는 playback_abort. 버튼 barge-in에는 중복 abort 없음 |
| 서버 VAD 후속 | 별도 요구가 생기면 연속 PCM 수신·시작/끝·취소·역압을 설계. 현재 일반 질문 계약에 recorder 청크를 바로 송신하지 않음 |

상태/완료 정책은 Kotlin `modules/audio-processing`와 기존 Web의 검증 사례를 참고했다. 입력 엔진은 버튼이며 기존 Silero VAD를 JS로 번역하지 않는다. 계약 정본: [오디오–Core 연동](../../docs/audio-core-handoff.md), [이벤트 코드](../../apps/core/src/glance_core/api/events.py).

## 검증 범위

Node 테스트는 가짜 RecorderManager/시계/공용 연결로 실제 모듈을 실행해 마지막 PCM 보존, 송신 순서, 취소·상한·입력 오류·정리 실패, 오래된 콜백, 세션 교체와 송신 실패를 확인한다. 새 런타임 의존성은 없다.

기기에서 확인할 것은 PCM16LE·콜백 순서·중단/종료 보장·JS/API 호환성, 24kHz 실제 출력과 실제 Core 왕복이다. 안경을 가진 팀원에게는 같은 빌드로 “질문 시작→3초 발화→제출”, “녹음 취소”, “15초 방치”, “녹음 중 연결 종료”를 실행하고 상태·크기·이벤트 로그를 돌려달라고 하면 된다. 녹음 내용은 로그나 Git에 넣지 않는다.

API 참고: [Rokid RecorderManager 0.20](https://open.rokid.com/aiui/api/media/media-capture?lang=en-US&version=0.20.0). 문서상 지원과 해당 안경의 실행 결과는 구분한다.

Studio 첫 실행과 안경테 탭 연결은 [준비 가이드](../../docs/aiui-audio-start.md)를 따른다.
